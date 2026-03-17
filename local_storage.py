import os
import logging

logger = logging.getLogger(__name__)

# ─── Storage path ────────────────────────────────────────────────────────────
# Windows:  LOCAL_STORAGE = "E:\\Proposal_Bot\\files\\"
# Linux:
LOCAL_STORAGE = "/srv/proposal_bot/files/"

def ensure_storage():
    """Create the storage directory if it doesn't exist."""
    try:
        os.makedirs(LOCAL_STORAGE, exist_ok=True)
        logger.info(f"Storage directory ready: {LOCAL_STORAGE}")
    except OSError as e:
        logger.error(f"Cannot create storage directory {LOCAL_STORAGE}: {e}")
        raise

def proposal_dir(proposal_id: str) -> str:
    """Return (and create) a subdirectory for a specific proposal."""
    path = os.path.join(LOCAL_STORAGE, str(proposal_id))
    os.makedirs(path, exist_ok=True)
    return path

def save_file(proposal_id: str, filename: str, data: bytes) -> str:
    """Save raw bytes to the proposal's storage folder. Returns full path."""
    folder = proposal_dir(proposal_id)
    filepath = os.path.join(folder, filename)
    with open(filepath, "wb") as f:
        f.write(data)
    logger.info(f"Saved file: {filepath}")
    return filepath

def list_files(proposal_id: str) -> list[str]:
    """List all files stored for a proposal."""
    folder = proposal_dir(proposal_id)
    if not os.path.isdir(folder):
        return []
    return [
        os.path.join(folder, fn)
        for fn in os.listdir(folder)
        if os.path.isfile(os.path.join(folder, fn))
    ]