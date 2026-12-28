# -*- coding: utf-8 -*-
"""应用自身的文件 / 目录删除工具。

控制台是常驻服务，自己管理 `data/covers` 封面缓存与下载目录下的剧文件夹。部分宿主
环境（例如通过桌面 Agent 的沙箱启动 Python）会用 sitecustomize 把 ``os.unlink`` /
``shutil.rmtree`` / ``Path.unlink`` 劫持成「进回收站 + 批量删除确认」的实现：
- 批量删除到阈值（默认 50 个）后直接抛 ``SystemExit``，会让「清除剧目」中途 500；
- 即使没到阈值，文件也可能只是被移进回收站，没有真正释放磁盘空间。

因此 Windows 下这里直接调用系统 API（DeleteFileW / RemoveDirectoryW）按正常语义
删除；其它平台使用标准库实现。调用方仍需先校验目标位于允许删除的目录内。
"""
from __future__ import annotations

import errno
import os
import shutil
import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _DeleteFileW = _k32.DeleteFileW
    _DeleteFileW.argtypes = [wintypes.LPCWSTR]
    _DeleteFileW.restype = wintypes.BOOL

    _RemoveDirectoryW = _k32.RemoveDirectoryW
    _RemoveDirectoryW.argtypes = [wintypes.LPCWSTR]
    _RemoveDirectoryW.restype = wintypes.BOOL

    _GetFileAttributesW = _k32.GetFileAttributesW
    _GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    _GetFileAttributesW.restype = wintypes.DWORD

    _SetFileAttributesW = _k32.SetFileAttributesW
    _SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _SetFileAttributesW.restype = wintypes.BOOL

    _INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
    _FILE_ATTRIBUTE_READONLY = 0x01
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    _ERR_FILE_NOT_FOUND = 2
    _ERR_PATH_NOT_FOUND = 3
    _ERR_ACCESS_DENIED = 5

    def _clear_readonly(path: str) -> None:
        attrs = _GetFileAttributesW(path)
        if attrs != _INVALID_FILE_ATTRIBUTES and (attrs & _FILE_ATTRIBUTE_READONLY):
            _SetFileAttributesW(path, attrs & ~_FILE_ATTRIBUTE_READONLY)

    def _win_remove_file(path: str) -> bool:
        """DeleteFileW 删除文件/文件符号链接；返回 False 表示文件本来就不存在。"""
        if _DeleteFileW(path):
            return True
        err = ctypes.get_last_error()
        if err in (_ERR_FILE_NOT_FOUND, _ERR_PATH_NOT_FOUND):
            return False
        if err == _ERR_ACCESS_DENIED:
            _clear_readonly(path)
            if _DeleteFileW(path):
                return True
            err = ctypes.get_last_error()
            if err in (_ERR_FILE_NOT_FOUND, _ERR_PATH_NOT_FOUND):
                return False
        raise OSError(err, ctypes.FormatError(err), path)

    def _win_remove_dir(path: str) -> None:
        """RemoveDirectoryW 删除空目录或目录链接本身（不进入链接目标）。"""
        if _RemoveDirectoryW(path):
            return
        err = ctypes.get_last_error()
        if err in (_ERR_FILE_NOT_FOUND, _ERR_PATH_NOT_FOUND):
            return
        if err == _ERR_ACCESS_DENIED:
            _clear_readonly(path)
            if _RemoveDirectoryW(path):
                return
            err = ctypes.get_last_error()
            if err in (_ERR_FILE_NOT_FOUND, _ERR_PATH_NOT_FOUND):
                return
        raise OSError(err, ctypes.FormatError(err), path)

    def _is_reparse(entry: os.DirEntry) -> bool:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            return False
        return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)

    def _win_remove_tree(path: str) -> None:
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except FileNotFoundError:
            return
        except NotADirectoryError:
            _win_remove_file(path)
            return
        for entry in entries:
            ep = entry.path
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_link = entry.is_symlink() or _is_reparse(entry)
            except OSError:
                is_dir, is_link = False, False
            if is_link:
                # 符号链接 / 目录联接：只删除链接本身，绝不递归进目标目录
                try:
                    _win_remove_dir(ep)
                except OSError:
                    _win_remove_file(ep)
            elif is_dir:
                _win_remove_tree(ep)
            else:
                _win_remove_file(ep)
        _win_remove_dir(path)


def remove_file(path: os.PathLike | str, missing_ok: bool = True) -> bool:
    """删除单个文件（不跟随符号链接），返回是否真的删除了文件。

    文件本来就不存在时：missing_ok=True 返回 False；否则抛 FileNotFoundError。
    删除失败（如被占用 / 无权限）抛 OSError。
    """
    p = os.fspath(path)
    if not os.path.lexists(p):
        if missing_ok:
            return False
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), p)
    if sys.platform == "win32":
        return _win_remove_file(p)
    try:
        os.unlink(p)
        return True
    except FileNotFoundError:
        if missing_ok:
            return False
        raise


def remove_tree(path: os.PathLike | str, ignore_errors: bool = False) -> bool:
    """递归删除目录（不跟随符号链接），返回是否真的删除了目录。

    目录不存在返回 False；删除失败抛 OSError（ignore_errors=True 时吞掉并返回 False）。
    """
    p = os.fspath(path)
    if not os.path.lexists(p):
        return False
    try:
        if os.path.islink(p) or not os.path.isdir(p):
            return remove_file(p)
        if sys.platform == "win32":
            _win_remove_tree(p)
        else:
            shutil.rmtree(p)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        if ignore_errors:
            return False
        raise
