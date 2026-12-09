# Third-party notices

The project's own code is under the MIT License ([LICENSE](LICENSE)). These bundled files are not, and keep
their own licenses:

| Files | What | License | Notice / license text |
|---|---|---|---|
| `fonts/NotoSansTC-*.ttf` | Noto Sans TC 2.004 | SIL Open Font License 1.1 | [fonts/OFL.txt](fonts/OFL.txt) — © 2014-2021 Adobe |
| `fonts/NotoSerifTC-*.ttf` | Noto Serif TC 2.003 | SIL Open Font License 1.1 | [fonts/OFL.txt](fonts/OFL.txt) — © 2017-2024 Adobe |
| `static/vendor/temml/temml.min.js` | Temml 0.14.0 (LaTeX → MathML) | MIT | [static/vendor/temml/LICENSE](static/vendor/temml/LICENSE) — © 2020 Ron Kok |
| `models/doclayout_yolo_docstructbench_imgsz1024.onnx` | DocLayout-YOLO DocStructBench weights, exported to ONNX | Apache License 2.0 | [models/LICENSE-Apache-2.0.txt](models/LICENSE-Apache-2.0.txt); see below |

## DocLayout-YOLO weights

`models/doclayout_yolo_docstructbench_imgsz1024.onnx` is an ONNX export (format conversion only, same detections)
of the pretrained weights published at https://huggingface.co/juliozhao/DocLayout-YOLO-DocStructBench, which the
model card lists under the Apache License 2.0 (full text: [models/LICENSE-Apache-2.0.txt](models/LICENSE-Apache-2.0.txt)).
The only change is the file format (PyTorch `.pt` → ONNX, exported with `doclayout_yolo`'s own `export()`).

The DocLayout-YOLO **code** (https://github.com/opendatalab/DocLayout-YOLO, `pip install doclayout-yolo`) is under
the AGPL-3.0. It is not included in this repository: the app runs the ONNX file with `onnxruntime`, and only
imports `doclayout_yolo` if you install it yourself to use the original `.pt` weights instead (see
`requirements.txt`).
