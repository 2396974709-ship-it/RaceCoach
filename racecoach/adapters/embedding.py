"""本机中文文本编码。只读取固定版本的 ONNX 与分词器，运行时不联网。"""

from functools import lru_cache
from hashlib import sha256
from pathlib import Path

import numpy as np

DIRECTORY = Path(__file__).resolve().parents[2] / "data" / "embedding"
REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
FILES = {
    "model.onnx": "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}


def verified_file(name: str) -> Path:
    """对照发布文件指纹，拒绝缺失、未下载完整或被替换的文件。"""
    path = DIRECTORY / name
    if not path.is_file() or sha256(path.read_bytes()).hexdigest() != FILES[name]:
        raise RuntimeError(f"本机模型文件 {name} 缺失或版本不符，请重新运行模型安装脚本。")
    return path


class LocalEmbedding:
    """将标题与正文编码到同一个 512 维空间。分词、池化或模型变更时须更新版本键。"""

    key = f"bge-small-zh-v1.5-int8-{REVISION}-cls-mean-v1"
    dimensions = 512

    def __init__(self):
        """按需初始化 CPU 推理会话，限制占用的线程数。"""
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(verified_file("tokenizer.json")))
        # 512 包含句首、句尾。保留溢出窗口，避免长段末尾的训练内容丢失。
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.no_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = ort.InferenceSession(str(verified_file("model.onnx")), options,
                                            providers=["CPUExecutionProvider"])

    def encode(self, texts: list[str], *, query: bool = False) -> np.ndarray:
        """返回每段一行向量。仅给查询加检索指令，长段按每个窗口的有效词数加权。"""
        prefix = "为这个句子生成表示以用于检索相关文章：" if query else ""
        result = np.zeros((len(texts), self.dimensions), dtype=np.float32)
        for index, text in enumerate(texts):
            encoded = self.tokenizer.encode(prefix + text)
            for window in [encoded, *encoded.overflowing]:
                ids = np.asarray([window.ids], dtype=np.int64)
                inputs = dict(input_ids=ids, attention_mask=np.ones_like(ids), token_type_ids=np.zeros_like(ids))
                hidden = self.session.run(["last_hidden_state"], inputs)[0]
                result[index] += hidden[0, 0] * max(1, ids.shape[1] - 2)
        return result


@lru_cache(maxsize=1)
def local_encoder() -> LocalEmbedding:
    """同一进程重复查询时复用已加载的模型。"""
    return LocalEmbedding()
