. "$PSScriptRoot/env.ps1"
python -m PyInstaller --noconfirm --onedir --name pilot --distpath build --workpath .cache/freeze --specpath .cache --paths backend --add-data "$root/backend/coldpilot/data:coldpilot/data" --collect-all faster_whisper --collect-all ctranslate2 --collect-all onnx_asr --collect-binaries sherpa_onnx --collect-all kokoro_onnx --collect-all espeakng_loader --collect-all phonemizer --collect-data tzdata --collect-binaries onnxruntime --collect-all av --collect-submodules dns --copy-metadata huggingface_hub --copy-metadata tokenizers --copy-metadata tqdm backend/sidecar.py
exit $LASTEXITCODE

