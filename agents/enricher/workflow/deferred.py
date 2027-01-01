"""Atomic job checkpoints scoped to one run. Resume only the extraction stage."""

from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import TypeAdapter

from agents.enricher.workflow.context import CompanyContext

_codec = TypeAdapter(CompanyContext)


class DeferredStore:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)

    def path(self, job):
        return self.folder / (
            sha256(job.model_dump_json().encode()).hexdigest() + ".json"
        )

    def save(self, context):
        with NamedTemporaryFile(dir=self.folder, delete=False) as f:
            f.write(_codec.dump_json(context))
        Path(f.name).replace(self.path(context.job))

    def load(self, job):
        context = _codec.validate_json(self.path(job).read_bytes())
        if context.job != job:
            raise ValueError("Checkpoint does not match job")
        return context

    def complete(self, job):
        self.path(job).unlink(missing_ok=True)
