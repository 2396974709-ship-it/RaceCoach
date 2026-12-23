"""显式下载固定版本的中文检索模型。只访问模型仓库，不读取知识库或个人数据。"""

import sys
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from racecoach.adapters.embedding import DIRECTORY, FILES, REVISION


def main():
    """下载到同目录临时文件，校验成功才替换；失败时保留原文件。"""
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    for name, digest in FILES.items():
        target = DIRECTORY / name
        if target.is_file() and sha256(target.read_bytes()).hexdigest() == digest:
            continue
        remote = "onnx/model_quantized.onnx" if name == "model.onnx" else name
        url = f"https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/{REVISION}/{remote}"
        with urlopen(url, timeout=90) as response:
            content = response.read(32 * 1024 * 1024)
        if sha256(content).hexdigest() != digest:
            raise RuntimeError(f"{name} 校验失败，未安装。")
        with NamedTemporaryFile(dir=DIRECTORY, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(content)
        try:
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    print("中文向量模型文件校验通过。")


if __name__ == "__main__":
    main()
