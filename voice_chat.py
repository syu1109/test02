"""音声会話の試作（Windows向け・1ファイル）

流れ: Enterで録音開始 → もう一度Enterで終了 → faster-whisperで文字起こし(ローカル)
      → 字幕表示 → claude -p に渡す(セッション継続) → 返事を表示 → Windows標準の声で読み上げ
終了: 「終わり」と言う / 録音待ちで q を入力
ログ: logs/voice_chat_YYYY-MM-DD.log に追記

テスト用オプション:
  --wav ファイル.wav   マイクの代わりに音声ファイルを1回分として使う
  --text "文章"        文字起こしも飛ばして文章を直接 claude に渡す
  --no-tts             読み上げしない
  --model small        Whisperのモデル名 (tiny / base / small ...)
"""
import argparse
import datetime
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs"
SAMPLE_RATE = 16000  # Whisperは16kHzモノラルが基本

# 声で返事する用のお願い（短く・記号なし・日本語）
VOICE_STYLE = (
    "あなたは音声会話の相手です。返事は読み上げられるので、日本語の話し言葉で、"
    "1〜3文の短さにしてください。Markdown・箇条書き・絵文字・コードは使わないでください。"
)

QUIT_WORDS = {"終わり", "おわり", "終わりです", "おわりです", "終了", "終わります"}


def setup_console():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def log_write(text):
    """日付つきログへ追記（1日1ファイル）"""
    LOG_DIR.mkdir(exist_ok=True)
    now = datetime.datetime.now()
    path = LOG_DIR / f"voice_chat_{now:%Y-%m-%d}.log"
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)
    return path


def is_quit(text):
    t = re.sub(r"[\s。、．，.,!！?？「」]", "", text)
    return t in QUIT_WORDS


# ---------- 録音 ----------
def record_until_enter():
    """Enterで開始→Enterで終了。float32のnumpy配列(16kHz,モノラル)を返す"""
    import numpy as np
    import sounddevice as sd

    chunks = []

    def callback(indata, frames, time_info, status):
        chunks.append(indata.copy())

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", callback=callback):
        print("● 録音中... 話し終わったらもう一度 Enter")
        input()
    if not chunks:
        return np.zeros(0, dtype="float32")
    return np.concatenate(chunks)[:, 0]


def load_wav(path):
    import numpy as np

    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise RuntimeError("16bit PCMのwavだけ対応しています")
        ch, rate = w.getnchannels(), w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype("float32") / 32768
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    if rate != SAMPLE_RATE:  # 簡易リサンプル
        n = int(len(data) * SAMPLE_RATE / rate)
        data = np.interp(np.linspace(0, len(data) - 1, n), np.arange(len(data)), data).astype("float32")
    return data


# ---------- 文字起こし ----------
def load_model(name):
    from faster_whisper import WhisperModel

    print(f"音声認識モデル '{name}' を読み込み中（初回は自動ダウンロードで時間がかかります）...")
    t = time.time()
    model = WhisperModel(name, device="cpu", compute_type="int8")
    print(f"  読み込み完了 {time.time() - t:.1f}秒")
    return model


def transcribe(model, audio):
    segments, _ = model.transcribe(
        audio, language="ja", beam_size=1, vad_filter=True, condition_on_previous_text=False
    )
    return "".join(s.text for s in segments).strip()


# ---------- claude -p ----------
class ClaudeSession:
    def __init__(self):
        self.exe = shutil.which("claude")
        if not self.exe:
            raise RuntimeError("claude コマンドが見つかりません（Claude Codeのインストールとログインが必要）")
        self.sid = str(uuid.uuid4())
        self.started = False  # 1回成功したら --resume に切り替える

    def ask(self, text):
        sid_opt = ["--resume", self.sid] if self.started else ["--session-id", self.sid]
        # プロンプトは標準入力で渡す（Windowsの引用符問題を避ける）。--toolsは複数値を取るので最後に置く
        cmd = [self.exe, "-p", *sid_opt, "--append-system-prompt", VOICE_STYLE, "--tools", ""]
        r = subprocess.run(
            cmd, input=text, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=180, cwd=str(HERE),
        )
        if r.returncode != 0:
            raise RuntimeError(f"claude -p が失敗 (終了コード{r.returncode}): {(r.stderr or r.stdout).strip()[:500]}")
        self.started = True
        return r.stdout.strip()


# ---------- 読み上げ（Windows標準 System.Speech） ----------
PS_SCRIPT = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -eq 'ja-JP' } | Select-Object -First 1
if ($v) { $s.SelectVoice($v.VoiceInfo.Name) } else { [Console]::Error.WriteLine('NO_JA_VOICE') }
$t = Get-Content -Raw -Encoding UTF8 -LiteralPath $env:VOICE_TEXT_FILE
$s.Speak($t)
"""


def speak(text):
    """読み上げ。戻り値は警告文(なければ空)"""
    if os.name != "nt":
        return "読み上げスキップ（Windows以外）"
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8-sig") as f:
        f.write(text)
        tmp = f.name
    try:
        env = dict(os.environ, VOICE_TEXT_FILE=tmp)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", PS_SCRIPT],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        )
        if r.returncode != 0:
            return f"読み上げ失敗: {r.stderr.strip()[:300]}"
        if "NO_JA_VOICE" in r.stderr:
            return "日本語の音声が未インストールのため既定の声で読みました（Windowsの設定→音声認識/音声合成で日本語を追加）"
        return ""
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ---------- 1回分の会話 ----------
def one_turn(text, claude, use_tts, t_stt):
    print(f"\n【字幕】{text}")
    t0 = time.time()
    reply = claude.ask(text)
    t_claude = time.time() - t0
    print(f"\n【返事】{reply}\n")
    t_tts = 0.0
    warn = ""
    if use_tts and reply:
        t0 = time.time()
        warn = speak(reply)
        t_tts = time.time() - t0
        if warn:
            print(f"  ※{warn}")
    print(f"  (文字起こし {t_stt:.1f}秒 / claude {t_claude:.1f}秒 / 読み上げ {t_tts:.1f}秒)")
    now = datetime.datetime.now()
    log_write(
        f"[{now:%Y-%m-%d %H:%M:%S}] 話した内容: {text}\n"
        f"    返事: {reply}\n"
        f"    秒数: 文字起こし {t_stt:.1f} / claude {t_claude:.1f} / 読み上げ {t_tts:.1f}"
        f"{' / 注意: ' + warn if warn else ''}\n"
    )


def main():
    setup_console()
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="small")
    ap.add_argument("--wav")
    ap.add_argument("--text")
    ap.add_argument("--no-tts", action="store_true")
    args = ap.parse_args()

    # API課金を避ける: キーが設定されていたら止める
    if os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY が設定されています。API課金になるため中止します。環境変数を消してから再実行してください。")
        return 2

    claude = ClaudeSession()
    use_tts = not args.no_tts
    log_path = log_write(f"\n===== 開始 {datetime.datetime.now():%Y-%m-%d %H:%M:%S} セッション{claude.sid} =====\n")
    print(f"ログ: {log_path}")

    if args.text:  # 文字起こしを飛ばすテスト
        one_turn(args.text, claude, use_tts, 0.0)
        return 0

    model = load_model(args.model)

    if args.wav:  # 音声ファイルでのテスト（1回だけ）
        t0 = time.time()
        text = transcribe(model, load_wav(args.wav))
        t_stt = time.time() - t0
        if not text:
            print("文字になりませんでした")
            return 1
        one_turn(text, claude, use_tts, t_stt)
        return 0

    import numpy as np
    import sounddevice as sd

    try:
        print(f"マイク: {sd.query_devices(kind='input')['name']}")
    except Exception as e:
        print(f"マイクが見つかりません: {e}")
        return 1

    print("\nEnterで録音開始 / q + Enter で終了（「終わり」と話しても終了）")
    while True:
        cmd = input("\n[Enter=録音開始 / q=終了] ").strip().lower()
        if cmd == "q":
            break
        audio = record_until_enter()
        if len(audio) < SAMPLE_RATE * 0.5 or float(np.abs(audio).max()) < 0.005:
            print("  音が短い/小さいため聞き取れませんでした。もう一度どうぞ。")
            continue
        t0 = time.time()
        text = transcribe(model, audio)
        t_stt = time.time() - t0
        if not text:
            print("  文字になりませんでした。もう一度どうぞ。")
            continue
        if is_quit(text):
            print(f"\n【字幕】{text}\n終了します。")
            log_write(f"[{datetime.datetime.now():%H:%M:%S}] 話した内容: {text}（終了の合図）\n")
            break
        try:
            one_turn(text, claude, use_tts, t_stt)
        except Exception as e:
            print(f"  エラー: {e}")
            log_write(f"[{datetime.datetime.now():%H:%M:%S}] エラー: {e}\n")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except KeyboardInterrupt:
        code = 0
    except Exception as e:
        print(f"\n致命的エラー: {e}")
        code = 1
    sys.exit(code)
