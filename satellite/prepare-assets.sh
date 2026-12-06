#!/bin/sh
set -eu
asset_dir=/opt/poko/assets
mkdir -p "$asset_dir"
cd "$asset_dir"
for name in hey_jarvis_v0.1 embedding_model melspectrogram; do
    curl --fail --silent --show-error --location --retry 3 \
        "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/$name.onnx" -o "$name.onnx"
done
sha256sum -c <<'HASHES'
94a13cfe60075b132f6a472e7e462e8123ee70861bc3fb58434a73712ee0d2cb  hey_jarvis_v0.1.onnx
70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f  embedding_model.onnx
ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f  melspectrogram.onnx
HASHES

farewell() {
    espeak-ng -v cmn -w /tmp/prompt.wav "$2"
    sox /tmp/prompt.wav -b 16 "$1.wav" rate 24000
}
farewell sleep '我先休息囉，需要我再叫我。'
farewell sleep-busy '剛剛的事我還在背景處理，我先休息囉。下次叫我，我再跟你說結果。'
