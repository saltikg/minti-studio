#!/usr/bin/env bash
set -euo pipefail
# Optional lab-only dependencies live outside the app venv so Torch/Transformers
# cannot alter normal web or worker imports. Models still load lazily and CPU-only.
ALIGN_VENV="${WORD_TIMING_ALIGN_VENV:-.word-timing-venv}"
python3 -m venv --clear "$ALIGN_VENV"
"$ALIGN_VENV/bin/python" -m pip install --upgrade pip
"$ALIGN_VENV/bin/python" -m pip install \
  --index-url https://download.pytorch.org/whl/cpu \
  'torch==2.8.0+cpu' 'torchaudio==2.8.0+cpu' 'torchvision==0.23.0+cpu'
"$ALIGN_VENV/bin/python" -m pip install whisperx 'git+https://github.com/MahmoudAshraf97/ctc-forced-aligner.git'
