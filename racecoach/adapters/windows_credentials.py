"""使用当前 Windows 用户的凭据管理器保存令牌。"""
#凭据引用就是取令牌用的编号。后端先从 MySQL 查到这个编号，再去 Windows 取对应的令牌
import ctypes as c
import json
import zlib
from ctypes import wintypes as w

GENERIC = 1
LOCAL_MACHINE = 2
NOT_FOUND = 1168
MAX_BYTES = 2560


class Credential(c.Structure):
    """表示 Windows 凭据接口使用的原生结构体，供 Python 与系统交换数据。"""

    # 对应微软的 CREDENTIALW，字段顺序由 Windows API 决定。
    _fields_ = [
        ("flags", w.DWORD), ("type", w.DWORD), ("target", w.LPWSTR),
        ("comment", w.LPWSTR), ("last_written", w.FILETIME),
        ("size", w.DWORD), ("blob", c.POINTER(w.BYTE)), ("persist", w.DWORD),
        ("attribute_count", w.DWORD), ("attributes", c.c_void_p),
        ("target_alias", w.LPWSTR), ("username", w.LPWSTR),
    ]


class WindowsCredentialStore:
    """按本地引用存取高驰令牌，授权业务通过这个类访问 Windows 凭据管理器。"""
    def __init__(self):
        """绑定 Windows 凭据函数的参数和返回类型，供后续调用。"""
        self.api = c.WinDLL("Advapi32", use_last_error=True)
        credential_pointer = c.POINTER(Credential)
        self.api.CredWriteW.argtypes = (credential_pointer, w.DWORD)
        self.api.CredReadW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(credential_pointer))
        self.api.CredDeleteW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD)
        self.api.CredFree.argtypes = (c.c_void_p,)
        self.api.CredFree.restype = None
        for name in ("CredWriteW", "CredReadW", "CredDeleteW"):
            getattr(self.api, name).restype = w.BOOL

    def save(self, ref: str, tokens: dict) -> None:
        # 把访问令牌和刷新令牌保存在同一条凭据中。
        """将同一授权的访问令牌和刷新令牌写入一条凭据，超出容量时报告错误。"""
        packed = zlib.compress(json.dumps(tokens, separators=(",", ":")).encode())
        if len(packed) > MAX_BYTES:
            raise OSError("高驰令牌超过 Windows 凭据存储容量。")
        buffer = (w.BYTE * len(packed)).from_buffer_copy(packed)
        item = Credential(type=GENERIC, target=ref, size=len(packed), blob=buffer, persist=LOCAL_MACHINE)
        if not self.api.CredWriteW(c.byref(item), 0):
            raise c.WinError(c.get_last_error())

    def read(self, ref: str) -> dict | None:
        """读取并解压指定凭据。不存在时返回 None，其他系统错误交给调用者。"""
        item = c.POINTER(Credential)()
        if not self.api.CredReadW(ref, GENERIC, 0, c.byref(item)):
            error = c.get_last_error()
            if error == NOT_FOUND:
                return None
            raise c.WinError(error)
        try:
            packed = c.string_at(item.contents.blob, item.contents.size)
            return json.loads(zlib.decompress(packed))
        finally:
            # 读取接口分配的缓冲区由 Windows 提供，解码成功或失败都要归还。
            self.api.CredFree(item)

    def delete(self, ref: str) -> None:
        """删除指定凭据。系统已无该记录时视为清理完成。"""
        if not self.api.CredDeleteW(ref, GENERIC, 0):
            error = c.get_last_error()
            if error != NOT_FOUND:
                raise c.WinError(error)
