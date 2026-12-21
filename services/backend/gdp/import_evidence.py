"""Signed import publication with a current source-stop check at replacement."""
from __future__ import annotations

import hashlib
import hmac
import os
import tempfile
from pathlib import Path
from typing import Any

from gdp.blob_files import regular_file
from gdp.contracts import canonical_json
from gdp.project_config import ProjectError
from gdp.sheet_codec import pretty_json


def write_signed_import(store: Any, path: Path, data: dict[str, Any], limit: int) -> None:
    # Only import stores call this helper. Global registry stores and terminal
    # background error acknowledgements retain their existing write behavior.
    with store.storage.locked():
        store.storage.require_current_write()
        store.directory()
        values = {**data, "format_version": 1, "project_id": store.project_id}
        signature = hmac.new(store.key(create=True), canonical_json(values), hashlib.sha256).hexdigest()
        source = pretty_json({**values, "signature": signature})
        if len(source) > limit:
            raise ProjectError("question_size", "질문 작업 상태 크기 한도를 넘었습니다.", 413)
        if path.exists():
            with regular_file(path, private=True):
                pass
        descriptor, name = tempfile.mkstemp(prefix="question-", dir=store.root)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(source)
                handle.flush()
                os.fsync(handle.fileno())
            store.storage.require_current_write()
            os.replace(temporary, path)
            if os.name != "nt":
                directory = os.open(store.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)
