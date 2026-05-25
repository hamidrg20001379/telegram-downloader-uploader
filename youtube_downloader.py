import os
import subprocess
from dataclasses import dataclass
from typing import Dict, Optional


@dataclass(frozen=True)
class DownloadPreset:
    name: str
    url: str
    output_template: str
    quality: int = 480
    archive_file: str = "history.hist"
    embed_subs: bool = False
    write_auto_subs: bool = False
    write_playlist_metafiles: bool = True
    break_on_existing: bool = True
    add_chapters: bool = True
    sponsorblock_mark_all: bool = True


PRESETS: Dict[str, DownloadPreset] = {
    "history_480": DownloadPreset(
        name="history_480",
        url="https://www.youtube.com/playlist?list=PLALI87Voa_iaHErqfIdV4G6spPV2RyBDz",
        output_template="%(playlist)s/%(playlist_index)s - %(title)s.%(ext)s",
        quality=480,
        archive_file="history.hist",
        embed_subs=True,
    ),
    "sara_shorts": DownloadPreset(
        name="sara_shorts",
        url="https://www.youtube.com/@Sara.Sollymann/shorts",
        output_template="%(playlist)s/%(upload_date)s - %(title)s.%(ext)s",
        quality=480,
        archive_file="history.hist",
        embed_subs=True,
    ),
    "history_1080": DownloadPreset(
        name="history_1080",
        url="https://www.youtube.com/playlist?list=PLALI87Voa_iYwkFt6tTNGBQP1914Cespk",
        output_template="%(playlist)s/%(playlist_index)s - %(title)s.%(ext)s",
        quality=1080,
        archive_file="history.hist",
        embed_subs=True,
        write_auto_subs=True,
        write_playlist_metafiles=False,
    ),
}


def list_presets() -> str:
    return "\n".join([f"- {key}: {preset.url}" for key, preset in PRESETS.items()])


def _build_quality_selector(max_height: int) -> str:
    return f"bv*[height<={max_height}][ext=mp4]+ba/b[height<={max_height}]/wv*+ba/w"


def run_download(
    preset_name: str,
    home_dir: str = "/content/drive/MyDrive/Downs",
    temp_dir: str = "/content",
    drive_root: str = "/content/drive/MyDrive",
    max_downloads: Optional[int] = None,
) -> str:
    if preset_name not in PRESETS:
        raise ValueError(f"Unknown preset '{preset_name}'. Available presets:\n{list_presets()}")

    preset = PRESETS[preset_name]
    archive_path = os.path.join(drive_root, preset.archive_file)
    quality_selector = _build_quality_selector(preset.quality)

    command = [
        "yt-dlp",
        "-f",
        quality_selector,
        "-o",
        preset.output_template,
        preset.url,
        "--download-archive",
        archive_path,
        "-P",
        f"temp:{temp_dir}",
        "-P",
        f"home:{home_dir}",
    ]

    if preset.write_playlist_metafiles:
        command.append("--write-playlist-metafiles")
    if preset.break_on_existing:
        command.append("--break-on-existing")
    if preset.add_chapters:
        command.append("--add-chapters")
    if preset.sponsorblock_mark_all:
        command.extend(["--sponsorblock-mark", "all"])
    if preset.embed_subs:
        command.append("--embed-subs")
    if preset.write_auto_subs:
        command.append("--write-automatic-subs")
    if max_downloads is not None:
        command.extend(["--max-downloads", str(max_downloads)])

    process = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if process.returncode != 0:
        raise RuntimeError(process.stdout)
    return process.stdout[-4000:] if process.stdout else "Download completed."
