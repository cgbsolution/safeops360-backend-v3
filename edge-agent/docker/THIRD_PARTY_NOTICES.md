# Third-party notices: SafeOps Vision Edge Agent image

The full licence record (with source URLs, versions and SHA-256 of every model file) is
`docs/vision/MODEL_LICENSES.md` in the SafeOps360 frontend repository. This file ships inside the
image to satisfy attribution and notice requirements.

## Models (baked into /opt/edge-agent/models)

- **YOLOX** (yolox_s, yolox_tiny, yolox_nano; release 0.1.1rc0), Copyright (c) 2021-2022 Megvii Inc.
  Licensed under the Apache License, Version 2.0. https://github.com/Megvii-BaseDetection/YOLOX
- **YuNet** face detector (face_detection_yunet_2023mar.onnx), Copyright (c) 2020 Shiqi Yu.
  MIT License. https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet

## Native libraries

- **FFmpeg 9.0.2**, built from source by this image with `--disable-gpl --disable-nonfree`
  (GNU LGPL v2.1 or later). Shared libraries in /opt/ffmpeg/lib, unmodified source:
  https://ffmpeg.org/releases/ffmpeg-9.0.2.tar.xz . You may replace these libraries with your own
  build of the same version. Written offer: the exact configure line is in docker/Dockerfile.*.
- **libvpx** (Debian package), BSD-3-Clause, WebM Project.
- **nv-codec-headers** (CUDA image only, build-time headers), MIT.
- **GEOS** (bundled in the shapely wheel), GNU LGPL v2.1, dynamically linked, unmodified.
- **OpenCV's bundled FFmpeg** (inside the opencv-python-headless wheel), GNU LGPL v2.1, unmodified.

## Python packages

- PyAV 19.0.2 (BSD-3-Clause), built from source against the LGPL FFmpeg above.
- OpenCV / opencv-python-headless (Apache-2.0; packaging scripts MIT).
- ONNX Runtime / onnxruntime(-gpu) (MIT).
- NumPy (BSD-3-Clause; wheels bundle OpenBLAS (BSD-3-Clause) and libgfortran (GPL-3.0 with the
  GCC Runtime Library Exception)).
- shapely (BSD-3-Clause), cryptography (Apache-2.0 OR BSD-3-Clause), psutil (BSD-3-Clause),
  tzdata (Apache-2.0), flatbuffers (Apache-2.0), protobuf (BSD-3-Clause), packaging
  (Apache-2.0 OR BSD-2-Clause), cffi (MIT), pycparser (BSD-3-Clause).

## Base image

Debian 13 (python:3.12-slim-trixie) or Ubuntu 24.04 + NVIDIA CUDA runtime (CUDA image). These
carry their own OS package licences (e.g. glibc LGPL, bash/coreutils GPL as separate programs) and,
for the CUDA image, the NVIDIA CUDA/cuDNN redistribution terms. They are aggregated in the image,
not linked into the agent.
