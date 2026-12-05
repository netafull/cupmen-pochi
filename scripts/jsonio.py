"""JSONの読み書き(クローラと生成側で共通)。

・読み込み: ファイルが無ければ既定値。**ファイルがあるのにJSONとして読めなければ例外で止める**
  (既定値で続けると、新規急増の歯止めの基準や前回の一覧が空扱いになって歯止めが無効になるため)。
・書き込み: 同じディレクトリの一時ファイルに書いてから os.replace で置き換える(途中で落ちても壊れたファイルを残さない)。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class BrokenJSONError(RuntimeError):
    """ファイルはあるのにJSONとして読めない。メッセージにファイルパスを含む。"""


def load_json_file(path: Path, default):
    """path のJSONを返す。ファイルが無ければ default。壊れていれば BrokenJSONError。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except UnicodeDecodeError as e:
        raise BrokenJSONError(f"JSONが壊れています(文字コード不正): {path}: {e}") from e
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise BrokenJSONError(f"JSONが壊れています: {path}: {e}") from e


def atomic_write_text(path: Path, text: str) -> None:
    """同じディレクトリの一時ファイルに書いて os.replace で置き換える。親ディレクトリは作る。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_write_json(path: Path, obj, **kw) -> None:
    kw.setdefault("ensure_ascii", False)
    atomic_write_text(path, json.dumps(obj, **kw))
