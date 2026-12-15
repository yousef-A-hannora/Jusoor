import re
import asyncio
from pathlib import Path

def _safe_json_filename(company_name: str | None) -> str:
    raw = (company_name or "unknown_company").strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw).strip(" .")
    return f"{cleaned or 'unknown_company'}.json"


def _write_profile_json(output_dir: Path, file_name: str, serialized_json: str) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    target_path = (output_dir / file_name).resolve()
    base_dir = output_dir.resolve()

    if base_dir not in target_path.parents:
        raise ValueError(f"Unsafe output path outside directory: {target_path}")

    with open(target_path, "w", encoding="utf-8") as f:
        f.write(serialized_json)
    return target_path


async def save_profile(result, settings, semaphore: asyncio.Semaphore | None = None) -> None:
    if result.profile is None:
        return

    serialized = result.profile.model_dump_json(indent=2)
    file_name = _safe_json_filename(result.profile.company_name)
    output_dir = Path(settings.profiler_output_dir)

    if semaphore is not None:
        async with semaphore: # guard concurrent writes with an asyncio.Semaphore if processing batches.
            await asyncio.to_thread(_write_profile_json, output_dir, file_name, serialized)
    else:
        await asyncio.to_thread(_write_profile_json, output_dir, file_name, serialized)

    print(serialized)
