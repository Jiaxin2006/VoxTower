"""Allow running VoicePilot via `python3 -m voicepilot`."""

from voicepilot.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
