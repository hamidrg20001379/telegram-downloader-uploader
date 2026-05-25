#!/usr/bin/env python3
# Telegram Download Daemon
# Author: Alfonso E.M. <alfonso@el-magnifico.org>
# You need to install telethon (and cryptg to speed up downloads)
import re
from os import getenv, path
from shutil import move
import subprocess
import math
import time
import random
import string
import os.path
from mimetypes import guess_extension
import pickle
import requests
import telethon
from sessionManager import getSession, saveSession
import itertools
from telethon import TelegramClient, events, __version__, Button
from telethon.tl.types import PeerChannel, DocumentAttributeFilename, DocumentAttributeVideo, UpdateNewChannelMessage
from telethon.tl.patched import Message
import logging
from telethon.tl.functions.messages import GetHistoryRequest
import datetime
import zipfile
from youtube_downloader import run_download, list_presets

logging.basicConfig(format='[%(levelname) 5s/%(asctime)s]%(name)s:%(message)s',
                    level=logging.WARNING)

import multiprocessing
import argparse
import asyncio

TDD_VERSION = "1.14"  # Updated version number
ZIP_UPLOAD_LIMIT_BYTES = int(1.8 * 1024 * 1024 * 1024)
ZIP_SPLIT_SAFETY_BYTES = 10 * 1024 * 1024

TELEGRAM_DAEMON_API_ID = getenv("TELEGRAM_DAEMON_API_ID")
TELEGRAM_DAEMON_API_HASH = getenv("TELEGRAM_DAEMON_API_HASH")
TELEGRAM_DAEMON_CHANNEL = getenv("TELEGRAM_DAEMON_CHANNEL")

TELEGRAM_DAEMON_SESSION_PATH = getenv("TELEGRAM_DAEMON_SESSION_PATH")

TELEGRAM_DAEMON_DEST = getenv("TELEGRAM_DAEMON_DEST", "/telegram-downloads")
TELEGRAM_DAEMON_TEMP = getenv("TELEGRAM_DAEMON_TEMP", "")
TELEGRAM_DAEMON_DUPLICATES = getenv("TELEGRAM_DAEMON_DUPLICATES", "rename")

TELEGRAM_DAEMON_TEMP_SUFFIX = "tdd"

parser = argparse.ArgumentParser(
    description="Script to download files from a Telegram Channel.")
parser.add_argument(
    "--api-id",
    required=TELEGRAM_DAEMON_API_ID == None,
    type=int,
    default=TELEGRAM_DAEMON_API_ID,
    help=
    'api_id from https://core.telegram.org/api/obtaining_api_id (default is TELEGRAM_DAEMON_API_ID env var)'
)
parser.add_argument(
    "--api-hash",
    required=TELEGRAM_DAEMON_API_HASH == None,
    type=str,
    default=TELEGRAM_DAEMON_API_HASH,
    help=
    'api_hash from https://core.telegram.org/api/obtaining_api_id (default is TELEGRAM_DAEMON_API_HASH env var)'
)
parser.add_argument(
    "--dest",
    type=str,
    default=TELEGRAM_DAEMON_DEST,
    help=
    'Destination path for downloaded files (default is /telegram-downloads).')
parser.add_argument(
    "--temp",
    type=str,
    default=TELEGRAM_DAEMON_TEMP,
    help=
    'Destination path for temporary files (default is using the same downloaded files directory).')
parser.add_argument(
    "--channel",
    required=TELEGRAM_DAEMON_CHANNEL == None,
    type=int,
    default=TELEGRAM_DAEMON_CHANNEL,
    help=
    'Channel id to download from it (default is TELEGRAM_DAEMON_CHANNEL env var'
)
parser.add_argument(
    "--duplicates",
    choices=["ignore", "rename", "overwrite"],
    type=str,
    default=TELEGRAM_DAEMON_DUPLICATES,
    help=
    '"ignore"=do not download duplicated files, "rename"=add a random suffix, "overwrite"=redownload and overwrite.'
)
args = parser.parse_args()

api_id = args.api_id
api_hash = args.api_hash
channel_id = args.channel
downloadFolder = args.dest
tempFolder = args.temp
duplicates = args.duplicates
worker_count = multiprocessing.cpu_count()
updateFrequency = 10
lastUpdate = 0

if not tempFolder:
    tempFolder = downloadFolder

# Edit these lines:
proxy = None


# End of interesting parameters

async def sendHelloMessage(client, peerChannel):
    entity = await client.get_entity(peerChannel)
    print("Telegram Download Daemon " + TDD_VERSION + " using Telethon " + __version__)

    buttons = build_main_buttons()

    await client.send_message(entity, "Telegram Download Daemon " + TDD_VERSION + " using Telethon " + __version__)
    await client.send_message(
        entity,
        "👋 Ready for your files. Use the buttons below for quick actions, or send a filename search.",
        buttons=buttons
    )


async def log_reply(message, reply):
    print(reply)
    await message.edit(reply)


def getRandomId(len):
    chars = string.ascii_lowercase + string.digits
    return ''.join(random.choice(chars) for x in range(len))


def getFilename(event: events.NewMessage.Event):
    file_id_hist = '/content/drive/MyDrive/PKLS/fih.pkl'
    fih = dict()
    if not os.path.exists(file_id_hist):
        with open(file_id_hist, 'wb') as f:
            pickle.dump(dict(), f)
    else:
        with open(file_id_hist, 'rb') as f:
            fih = pickle.load(f)
    import datetime
    mediaFileName = "unknown"
    file_id = None
    if hasattr(event.media, 'photo'):
        mediaFileName = str(event.media.photo.id) + ".jpeg"
        file_id = ('photo', event.media.photo.id)
    elif hasattr(event.media, 'document'):
        file_id = ('doc', event.document.id)
        for attribute in event.media.document.attributes:
            if isinstance(attribute, DocumentAttributeFilename):
                mediaFileName = attribute.file_name
                break
            if isinstance(attribute, DocumentAttributeVideo):
                if event.original_update.message.message != '':
                    mediaFileName = event.original_update.message.message
                else:
                    mediaFileName = str(event.message.media.document.id)
                mediaFileName += guess_extension(event.message.media.document.mime_type)

    mediaFileName = "".join(c for c in mediaFileName if c.isalnum() or c in "()._- ")
    key = fih.get(file_id, event.message.id)
    fih[file_id] = key
    with open(file_id_hist, 'wb') as f:
        pickle.dump(fih, f)
    name, ext = os.path.splitext(mediaFileName)
    mediaFileName = f'{key}_{name}'[:100] + ext
    return mediaFileName


in_progress = {}
pending_upload_options = {}
pending_upload_text_options = {}
SEARCH_ROOT = "/content/drive/MyDrive/Downs"


def parse_selection_command(command_text):
    normalized = command_text.strip().lower().replace(" ", "")
    match = re.fullmatch(r"(\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)((?:[dzxr]){0,4})", normalized)
    if not match:
        return None, None

    raw_indexes = match.group(1).split(",")
    selected_indexes = []
    for raw_index in raw_indexes:
        if "-" in raw_index:
            start_text, end_text = raw_index.split("-", 1)
            start_value = int(start_text)
            end_value = int(end_text)
            if start_value <= 0 or end_value <= 0 or end_value < start_value:
                return None, None
            selected_indexes.extend(range(start_value - 1, end_value))
        else:
            selected_index = int(raw_index) - 1
            if selected_index < 0:
                return None, None
            selected_indexes.append(selected_index)

    selected_indexes = list(dict.fromkeys(selected_indexes))

    suffix = match.group(2) or ""
    suffix_chars = set(suffix)
    if len(suffix_chars) != len(suffix):
        return None, None
    if "x" in suffix_chars and ("d" in suffix_chars or "z" in suffix_chars or "r" in suffix_chars):
        return None, None
    if "r" in suffix_chars and ("d" in suffix_chars or "z" in suffix_chars):
        return None, None

    action = {
        "upload": "x" not in suffix_chars and "r" not in suffix_chars,
        "delete": "d" in suffix_chars or "x" in suffix_chars or "r" in suffix_chars,
        "zip": "z" in suffix_chars or "r" in suffix_chars,
    }
    return selected_indexes, action


def delete_local_file(file_path):
    if not path.exists(file_path):
        return
    with open(file_path, "wb") as file_handle:
        file_handle.truncate(0)
    os.remove(file_path)


def delete_local_files(file_paths):
    for file_path in file_paths:
        delete_local_file(file_path)


def build_main_buttons():
    return [
        [Button.inline("📊 Status", b"status"), Button.inline("🕘 Latest Files", b"latest")],
        [Button.inline("📁 List Downloads", b"list"), Button.inline("🧹 Clean Temp", b"clean")],
        [Button.inline("✅ End List / Finish", b"endlist")],
    ]


def format_size(size):
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return "{0} {1}".format(int(value), unit)
            return "{0:.2f} {1}".format(value, unit)
        value /= 1024


def get_file_size(file_path):
    try:
        return path.getsize(file_path)
    except OSError:
        return 0


def get_missing_files(selected_files):
    return [relative_path for relative_path, file_path in selected_files if not path.exists(file_path)]


def build_selection_buttons(selection_token, options):
    buttons = []
    for index, (relative_path, _) in enumerate(options):
        label = "📤 {0}. {1}".format(index + 1, relative_path[:48])
        buttons.append([Button.inline(label, "uploadsel:{0}:{1}".format(selection_token, index).encode())])

    buttons.extend([
        [
            Button.inline("📤 Upload all", "uploadall:{0}".format(selection_token).encode()),
            Button.inline("🗜️ Zip all", "zipall:{0}".format(selection_token).encode()),
        ],
        [
            Button.inline("🗜️ Zip + delete", "zipdelete:{0}".format(selection_token).encode()),
            Button.inline("📦 Zip+remove only", "zipremove:{0}".format(selection_token).encode()),
        ],
        [
            Button.inline("🗑️ Delete all", "deleteall:{0}".format(selection_token).encode()),
        ],
        [Button.inline("❌ Cancel", "uploadcancel:{0}".format(selection_token).encode())],
    ])
    return buttons


def build_zip_parts(selected_files, base_folder, max_zip_bytes=ZIP_UPLOAD_LIMIT_BYTES):
    timestamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d_%H%M%S")
    batch_limit = max_zip_bytes - ZIP_SPLIT_SAFETY_BYTES
    batches = []
    current_batch = []
    current_size = 0
    oversized_files = []

    for relative_path, file_path in selected_files:
        file_size = get_file_size(file_path)
        if file_size > max_zip_bytes:
            oversized_files.append((relative_path, file_size))

        if current_batch and current_size + file_size > batch_limit:
            batches.append(current_batch)
            current_batch = []
            current_size = 0

        current_batch.append((relative_path, file_path, file_size))
        current_size += file_size

        if file_size > max_zip_bytes:
            batches.append(current_batch)
            current_batch = []
            current_size = 0

    if current_batch:
        batches.append(current_batch)

    zip_parts = []
    total_parts = len(batches)
    for part_index, batch in enumerate(batches, start=1):
        if total_parts == 1:
            zip_name = "selected_{0}.zip".format(timestamp)
        else:
            zip_name = "selected_{0}_part{1:03d}_of_{2:03d}.zip".format(timestamp, part_index, total_parts)
        zip_path = path.join(base_folder, zip_name)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            used_arcnames = set()
            for relative_path, file_path, _ in batch:
                arcname = relative_path.replace(os.sep, "/")
                if arcname in used_arcnames:
                    arcname = "{0}_{1}".format(len(used_arcnames) + 1, path.basename(relative_path))
                used_arcnames.add(arcname)
                zip_file.write(file_path, arcname=arcname)
        zip_parts.append((zip_path, [(relative_path, file_path) for relative_path, file_path, _ in batch]))

    return zip_parts, oversized_files


async def set_progress(filename, message, received, total):
    global lastUpdate
    global updateFrequency

    if received >= total:
        try:
            in_progress.pop(filename)
        except:
            pass
        return
    percentage = math.trunc(received / total * 10000) / 100

    progress_message = "{0} % ({1} / {2})".format(percentage, received, total)
    in_progress[filename] = progress_message

    currentTime = time.time()
    if (currentTime - lastUpdate) > updateFrequency:
        await log_reply(message, progress_message)
        lastUpdate = currentTime


def find_matching_files(query, limit=10):
    query_normalized = query.strip().lower()
    if not query_normalized:
        return []

    try:
        matches = []
        for root, _, files in os.walk(SEARCH_ROOT):
            for file_name in files:
                if query_normalized in file_name.lower():
                    full_path = path.join(root, file_name)
                    relative_path = path.relpath(full_path, SEARCH_ROOT)
                    matches.append((relative_path, full_path))
                    if len(matches) >= limit:
                        return sorted(matches, key=lambda item: item[0].lower())
    except Exception:
        return []

    matches.sort(key=lambda item: item[0].lower())
    return matches[:limit]


def get_latest_files(limit=10):
    try:
        latest = []
        for root, _, files in os.walk(SEARCH_ROOT):
            for file_name in files:
                full_path = path.join(root, file_name)
                relative_path = path.relpath(full_path, SEARCH_ROOT)
                modified_ts = path.getmtime(full_path)
                latest.append((relative_path, full_path, modified_ts))

        latest.sort(key=lambda item: item[2], reverse=True)
        return latest[:limit]
    except Exception:
        return []


def build_help_text(query=None):
    base = "Available commands: list, latest, status, clean, /endlist."
    filename_hint = "To upload an existing downloaded file, send part of its filename (searched under {0}).".format(
        SEARCH_ROOT
    )
    media_hint = "To send a new file for download, attach it as a document/photo in Telegram (paperclip icon)."
    if query:
        return "No local file matches for '{0}'. {1} {2}".format(query, filename_hint, media_hint)
    return "{0} {1} {2}".format(base, filename_hint, media_hint)


def build_selection_prompt(options, include_buttons_hint=True, include_option_list=True):
    prompt = "Select file(s):\n\n"
    if include_option_list:
        numbered_options = "\n".join(
            ["{0}. {1}".format(index + 1, relative_path) for index, (relative_path, _) in enumerate(options)]
        )
        prompt += "{0}\n\n".format(numbered_options)
    total_size = sum(get_file_size(file_path) for _, file_path in options)
    prompt += (
        "Total listed size: {0}. Zip uploads are split at {1} to stay under Telegram limits.\n\n".format(
            format_size(total_size), format_size(ZIP_UPLOAD_LIMIT_BYTES)
        ) +
        "Reply with a number like 1 to upload one file, or multiple like 1,2,3.\n"
        "Ranges are supported, for example: 1-6,8-12.\n"
        "Add suffixes:\n"
        "- d => upload and then delete local files (example: 1d, 1,2d)\n"
        "- x => delete local files without uploading (example: 1x, 1,2x)\n"
        "- z => zip selected files and upload the zip (example: 1,2,3z)\n"
        "- dz => zip selected files, upload zip, then delete originals (example: 1,2,3dz)\n"
        "Send 'cancel' to cancel."
    )
    if include_buttons_hint:
        prompt = "Tap a button for quick upload/zip/delete actions, or use text commands.\n\n" + prompt
    return prompt


with TelegramClient(getSession(), api_id, api_hash,
                    proxy=proxy).start() as client:
    saveSession(client.session)

    queue = asyncio.Queue()
    peerChannel = PeerChannel(channel_id)

    # Flag to control accepting new files
    accepting_files = True
    shutdown_event = asyncio.Event()

    async def upload_zip_parts(event, selected_files, delete_after_upload=False, edit_status=True):
        zip_parts, oversized_files = build_zip_parts(selected_files, tempFolder)
        if not zip_parts:
            message_text = "No files were available to zip."
            if edit_status:
                await event.edit(message_text)
            else:
                await event.reply(message_text)
            return

        split_note = ""
        if len(zip_parts) > 1:
            split_note = "\nSplit into {0} zip files so each part stays near the {1} limit.".format(
                len(zip_parts), format_size(ZIP_UPLOAD_LIMIT_BYTES)
            )
        if oversized_files:
            split_note += "\nWarning: these source files are already larger than {0} and may still be rejected by Telegram: {1}".format(
                format_size(ZIP_UPLOAD_LIMIT_BYTES),
                ", ".join(["{0} ({1})".format(name, format_size(size)) for name, size in oversized_files])
            )

        if edit_status:
            await event.edit("Creating zip upload(s)...{0}".format(split_note))
        else:
            await event.reply("Creating zip upload(s)...{0}".format(split_note))

        uploaded_zip_names = []
        try:
            for part_index, (zip_path, _) in enumerate(zip_parts, start=1):
                zip_name = path.basename(zip_path)
                zip_size = get_file_size(zip_path)
                status = "Uploading {0}/{1}: {2} ({3}) ...".format(
                    part_index, len(zip_parts), zip_name, format_size(zip_size)
                )
                if edit_status:
                    await event.edit(status)
                else:
                    await event.reply(status)
                await client.send_file(
                    peerChannel,
                    zip_path,
                    caption="Requested zip upload: {0}".format(zip_name)
                )
                uploaded_zip_names.append(zip_name)
        finally:
            for zip_path, _ in zip_parts:
                delete_local_file(zip_path)

        if delete_after_upload:
            delete_local_files([file_path for _, file_path in selected_files])

        final_message = "Uploaded zip file(s):\n{0}".format("\n".join(uploaded_zip_names))
        if delete_after_upload:
            final_message += "\nDeleted selected local files."
        if edit_status:
            await event.edit(final_message)
        else:
            await event.reply(final_message)

    async def upload_selected_files(event, selected_files, delete_after_upload=False, edit_status=True):
        for index, (relative_path, file_path) in enumerate(selected_files, start=1):
            status = "Uploading {0}/{1}: {2} ({3}) ...".format(
                index, len(selected_files), path.basename(file_path), format_size(get_file_size(file_path))
            )
            if edit_status:
                await event.edit(status)
            else:
                await event.reply(status)
            await client.send_file(
                peerChannel,
                file_path,
                caption="Requested upload: {0}".format(path.basename(file_path))
            )
            if delete_after_upload:
                delete_local_file(file_path)

        final_message = "Uploaded selected file(s)."
        if delete_after_upload:
            final_message += " Deleted local copies."
        if edit_status:
            await event.edit(final_message)
        else:
            await event.reply(final_message)

    def clear_selection(token, chat_id):
        pending_upload_options.pop(token, None)
        pending_upload_text_options.pop(chat_id, None)

    async def reject_missing_selection(event, token, options):
        missing_files = get_missing_files(options)
        if not missing_files:
            return False
        clear_selection(token, event.chat_id)
        await event.answer("Some files no longer exist. Please search again.", alert=True)
        await event.edit("Some selected files no longer exist:\n{0}\nPlease search again.".format(
            "\n".join(missing_files)
        ))
        return True


    # Handler for button clicks
    @client.on(events.CallbackQuery())
    async def callback_handler(event):
        global accepting_files
        data = event.data.decode('utf-8')

        if data == "endlist":
            accepting_files = False
            output = "End of list received. No more files will be accepted. Waiting for queued downloads to complete..."
            await event.answer("Processing end of list")
            await event.edit(output)

            # Check if queue is already empty to trigger shutdown
            if queue.empty() and not in_progress:
                shutdown_event.set()

        elif data == "status":
            try:
                output = "".join(["{0}: {1}\n".format(key, value) for (key, value) in in_progress.items()])
                if output:
                    output = "Active downloads:\n\n" + output
                else:
                    output = "No active downloads"
            except:
                output = "Some error occurred while checking the status. Retry."

            await event.answer("Retrieving status")
            await event.edit(output)

        elif data == "list":
            output = subprocess.run(["ls -l " + downloadFolder], shell=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT).stdout.decode('utf-8')
            await event.answer("Retrieving file list")
            await event.edit(output)

        elif data == "latest":
            latest_files = get_latest_files()
            if latest_files:
                latest_options = [(relative_path, full_path) for (relative_path, full_path, _) in latest_files]
                selection_token = getRandomId(8)
                pending_upload_options[selection_token] = latest_options
                pending_upload_text_options[event.chat_id] = latest_options
                buttons = build_selection_buttons(selection_token, latest_options)
                output = "Latest files in {0} (by modified time):\n\n".format(SEARCH_ROOT)
                output += "\n".join(
                    [
                        "{0}. {1} ({2})".format(
                            index + 1,
                            relative_path,
                            datetime.datetime.fromtimestamp(modified_ts).strftime("%Y-%m-%d %H:%M:%S"),
                        )
                        for index, (relative_path, _, modified_ts) in enumerate(latest_files)
                    ]
                )
                output += "\n\n" + build_selection_prompt(
                    latest_options,
                    include_buttons_hint=False,
                    include_option_list=False
                )
                await event.answer("Retrieving latest files")
                await event.edit(output, buttons=buttons)
                return
            else:
                output = "No files found in {0}.".format(SEARCH_ROOT)
            await event.answer("Retrieving latest files")
            await event.edit(output)

        elif data == "clean":
            output = "Cleaning " + tempFolder + "\n"
            output += subprocess.run(["rm " + tempFolder + "/*." + TELEGRAM_DAEMON_TEMP_SUFFIX], shell=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode('utf-8',
                                                                                                     errors='ignore')
            await event.answer("Cleaning temporary files")
            await event.edit(output)
        elif data.startswith("uploadsel:"):
            _, token, selected_index = data.split(":", 2)
            options = pending_upload_options.get(token)
            if not options:
                await event.answer("This selection expired. Please search again.", alert=True)
                return

            try:
                _, selected_path = options[int(selected_index)]
            except (ValueError, IndexError):
                await event.answer("Invalid file selection.", alert=True)
                return

            if not path.exists(selected_path):
                await event.answer("Selected file no longer exists.", alert=True)
                return

            await event.answer("Uploading selected file")
            selected_name = path.basename(selected_path)
            await event.edit("Uploading {0} ...".format(selected_name))
            await client.send_file(peerChannel, selected_path, caption="Requested upload: {0}".format(selected_name))
            await event.edit("Uploaded: {0}".format(selected_name))
            pending_upload_options.pop(token, None)
            pending_upload_text_options.pop(event.chat_id, None)
        elif data.startswith("uploadall:"):
            _, token = data.split(":", 1)
            options = pending_upload_options.get(token)
            if not options:
                await event.answer("This selection expired. Please search again.", alert=True)
                return
            if await reject_missing_selection(event, token, options):
                return
            await event.answer("Uploading all selected files")
            await upload_selected_files(event, options, delete_after_upload=False, edit_status=True)
            clear_selection(token, event.chat_id)
        elif data.startswith("zipall:"):
            _, token = data.split(":", 1)
            options = pending_upload_options.get(token)
            if not options:
                await event.answer("This selection expired. Please search again.", alert=True)
                return
            if await reject_missing_selection(event, token, options):
                return
            await event.answer("Zipping selected files")
            await upload_zip_parts(event, options, delete_after_upload=False, edit_status=True)
            clear_selection(token, event.chat_id)
        elif data.startswith("zipdelete:"):
            _, token = data.split(":", 1)
            options = pending_upload_options.get(token)
            if not options:
                await event.answer("This selection expired. Please search again.", alert=True)
                return
            if await reject_missing_selection(event, token, options):
                return
            await event.answer("Zipping selected files, then deleting")
            await upload_zip_parts(event, options, delete_after_upload=True, edit_status=True)
            clear_selection(token, event.chat_id)
        elif data.startswith("zipremove:"):
            _, token = data.split(":", 1)
            options = pending_upload_options.get(token)
            if not options:
                await event.answer("This selection expired. Please search again.", alert=True)
                return
            if await reject_missing_selection(event, token, options):
                return
            await event.answer("Zipping then removing files locally")
            zip_parts, _ = build_zip_parts(options, tempFolder)
            zip_names = [path.basename(zip_path) for zip_path, _ in zip_parts]
            delete_local_files([zip_path for zip_path, _ in zip_parts])
            delete_local_files([file_path for _, file_path in options])
            await event.edit("Created zip file(s) then removed zip and source files locally (no upload):\n{0}".format(
                "\n".join(zip_names)
            ))
            clear_selection(token, event.chat_id)
        elif data.startswith("deleteall:"):
            _, token = data.split(":", 1)
            options = pending_upload_options.get(token)
            if not options:
                await event.answer("This selection expired. Please search again.", alert=True)
                return
            if await reject_missing_selection(event, token, options):
                return
            await event.answer("Deleting selected files")
            delete_local_files([file_path for _, file_path in options])
            await event.edit("Deleted selected local file(s):\n{0}".format(
                "\n".join([relative_path for relative_path, _ in options])
            ))
            clear_selection(token, event.chat_id)
        elif data.startswith("uploadcancel:"):
            _, token = data.split(":", 1)
            pending_upload_options.pop(token, None)
            pending_upload_text_options.pop(event.chat_id, None)
            await event.answer("Upload selection cancelled")
            await event.edit("File upload selection cancelled.")


    @client.on(events.NewMessage())
    async def handler(event):
        global accepting_files

        if event.to_id != peerChannel:
            return

        try:
            if not event.media and event.message:
                command_raw = event.message.message.strip()
                command = command_raw.lower()
                output = "Unknown command"
                chat_key = event.chat_id

                pending_text_options = pending_upload_text_options.get(chat_key, [])
                if pending_text_options:
                    if command == "cancel":
                        pending_upload_text_options.pop(chat_key, None)
                        await event.reply("File selection cancelled.")
                        return

                    selected_indexes, selection_action = parse_selection_command(command)
                    if selected_indexes is not None:
                        if any(index < 0 or index >= len(pending_text_options) for index in selected_indexes):
                            await event.reply(
                                "Invalid selection. Use numbers between 1 and {0}, optionally with suffix d/x/z/r.".format(
                                    len(pending_text_options)
                                )
                            )
                            return

                        selected_files = [pending_text_options[index] for index in selected_indexes]
                        missing_files = get_missing_files(selected_files)
                        if missing_files:
                            await event.reply(
                                "Some selected files no longer exist:\n{0}\nPlease search again.".format(
                                    "\n".join(missing_files)
                                )
                            )
                            pending_upload_text_options.pop(chat_key, None)
                            return

                        if selection_action["zip"] and not selection_action["upload"]:
                            zip_parts, oversized_files = build_zip_parts(selected_files, tempFolder)
                            zip_names = [path.basename(zip_path) for zip_path, _ in zip_parts]
                            delete_local_files([zip_path for zip_path, _ in zip_parts])
                            delete_local_files([file_path for _, file_path in selected_files])
                            output = "Created zip file(s) and removed everything locally without uploading:\n{0}".format(
                                "\n".join(zip_names)
                            )
                            if oversized_files:
                                output += "\nOversized source files (info): {0}".format(
                                    ", ".join(["{0} ({1})".format(name, format_size(size)) for name, size in oversized_files])
                                )
                            await event.reply(output)
                            pending_upload_text_options.pop(chat_key, None)
                            return

                        if selection_action["delete"] and not selection_action["upload"]:
                            delete_local_files([file_path for _, file_path in selected_files])
                            await event.reply("Deleted local file(s):\n{0}".format(
                                "\n".join([relative_path for relative_path, _ in selected_files])
                            ))
                            pending_upload_text_options.pop(chat_key, None)
                            return

                        if selection_action["zip"] and selection_action["upload"]:
                            await upload_zip_parts(
                                event,
                                selected_files,
                                delete_after_upload=selection_action["delete"],
                                edit_status=False
                            )
                            pending_upload_text_options.pop(chat_key, None)
                            return

                        if selection_action["zip"] and not selection_action["upload"]:
                            zip_parts, oversized_files = build_zip_parts(selected_files, tempFolder)
                            zip_names = [path.basename(zip_path) for zip_path, _ in zip_parts]
                            delete_local_files([zip_path for zip_path, _ in zip_parts])
                            delete_local_files([file_path for _, file_path in selected_files])
                            output = "Created zip file(s) and removed everything locally without uploading:\n{0}".format(
                                "\n".join(zip_names)
                            )
                            if oversized_files:
                                output += "\nOversized source files (info): {0}".format(
                                    ", ".join(["{0} ({1})".format(name, format_size(size)) for name, size in oversized_files])
                                )
                            await event.reply(output)
                            pending_upload_text_options.pop(chat_key, None)
                            return

                        await upload_selected_files(
                            event,
                            selected_files,
                            delete_after_upload=selection_action["delete"],
                            edit_status=False
                        )
                        pending_upload_text_options.pop(chat_key, None)
                        return

                if command == "list":
                    output = subprocess.run(["ls -l " + downloadFolder], shell=True, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT).stdout.decode('utf-8')
                elif command == "status":
                    try:
                        output = "".join(["{0}: {1}\n".format(key, value) for (key, value) in in_progress.items()])
                        if output:
                            output = "Active downloads:\n\n" + output
                        else:
                            output = "No active downloads"
                    except:
                        output = "Some error occurred while checking the status. Retry."
                elif command == "clean":
                    output = "Cleaning " + tempFolder + "\n"
                    output += subprocess.run(["rm " + tempFolder + "/*." + TELEGRAM_DAEMON_TEMP_SUFFIX], shell=True,
                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode('utf-8',
                                                                                                             errors='ignore')
                elif command == "/endlist" or command == 'en':
                    accepting_files = False
                    output = "End of list received. No more files will be accepted. Waiting for queued downloads to complete..."

                    # Check if queue is already empty to trigger shutdown
                    if queue.empty() and not in_progress:
                        shutdown_event.set()
                elif command.startswith(":download"):
                    parts = command_raw.split()
                    if len(parts) == 1 or parts[1].lower() in {"help", "list"}:
                        output = "Usage: :download <preset> [max_downloads]\nAvailable presets:\n{0}".format(list_presets())
                    else:
                        preset_name = parts[1].strip()
                        max_downloads = None
                        if len(parts) > 2:
                            try:
                                max_downloads = int(parts[2])
                            except ValueError:
                                await event.reply("max_downloads must be an integer.")
                                return
                        await event.reply("Starting yt-dlp job for preset: {0}".format(preset_name))
                        try:
                            result = run_download(preset_name, max_downloads=max_downloads)
                            output = "Download finished for {0}.\n\n{1}".format(preset_name, result)
                        except Exception as exc:
                            output = "Download failed for {0}: {1}".format(preset_name, str(exc))
                elif command == "latest":
                    latest_files = get_latest_files()
                    if latest_files:
                        latest_options = [(relative_path, full_path) for (relative_path, full_path, _) in latest_files]
                        pending_upload_text_options[chat_key] = latest_options
                        selection_token = getRandomId(8)
                        pending_upload_options[selection_token] = latest_options
                        buttons = build_selection_buttons(selection_token, latest_options)
                        output = "Latest files in {0} (by modified time):\n\n".format(SEARCH_ROOT)
                        output += "\n".join(
                            [
                                "{0}. {1} ({2})".format(
                                    index + 1,
                                    relative_path,
                                    datetime.datetime.fromtimestamp(modified_ts).strftime("%Y-%m-%d %H:%M:%S"),
                                )
                                for index, (relative_path, _, modified_ts) in enumerate(latest_files)
                            ]
                        )
                        output += "\n\n" + build_selection_prompt(
                            latest_options,
                            include_buttons_hint=False,
                            include_option_list=False
                        )
                        await event.reply(output, buttons=buttons)
                        return
                    else:
                        output = "No files found in {0}.".format(SEARCH_ROOT)
                else:
                    matching_files = find_matching_files(command_raw)
                    if matching_files:
                        selection_token = getRandomId(8)
                        pending_upload_options[selection_token] = matching_files
                        pending_upload_text_options[chat_key] = matching_files
                        buttons = build_selection_buttons(selection_token, matching_files)
                        output = build_selection_prompt(matching_files)
                        await event.reply(output, buttons=buttons)
                        return

                    buttons = build_main_buttons()

                    output = build_help_text(command_raw)
                    await event.reply(output, buttons=buttons)
                    return

                await log_reply(event, output)

            if event.media and accepting_files:
                if hasattr(event.media, 'document') or hasattr(event.media, 'photo'):
                    filename = getFilename(event)
                    if (path.exists(
                            "{0}/{1}.{2}".format(tempFolder, filename, TELEGRAM_DAEMON_TEMP_SUFFIX)) or path.exists(
                        "{0}/{1}".format(downloadFolder, filename))) and duplicates == "ignore":
                        message = await event.reply("{0} already exists. Ignoring it.".format(filename))
                    else:
                        message = await event.reply("{0} added to queue".format(filename))
                        await queue.put([event, message])
                else:
                    message = await event.reply("That is not downloadable. Try to send it as a file.")
            elif event.media and not accepting_files:
                await event.reply(
                    "Not accepting new files. Click 'End List' button earlier. Please wait for current downloads to finish.")

        except Exception as e:
            print('Events handler error: ', e)


    async def worker():
        while True:
            try:
                element = await queue.get()
                event = element[0]
                message = element[1]
                filename = getFilename(event)
                finished_hist = '/content/drive/MyDrive/PKLS/fh.pkl'
                fh = set()
                if os.path.exists(finished_hist):
                    with open(finished_hist, 'rb') as f:
                        fh = pickle.load(f)

                fileName, fileExtension = os.path.splitext(filename)
                tempfilename = fileName + "-" + getRandomId(8) + fileExtension

                if path.exists(
                        "{0}/{1}.{2}".format(tempFolder, tempfilename, TELEGRAM_DAEMON_TEMP_SUFFIX)) or path.exists(
                    "{0}/{1}".format(downloadFolder, filename)):
                    if duplicates == "rename":
                        filename = tempfilename

                if hasattr(event.media, 'photo'):
                    size = 0
                else:
                    size = event.media.document.size

                await log_reply(
                    message,
                    "Downloading file {0} ({1} bytes)".format(filename, size)
                )

                download_callback = lambda received, total: set_progress(filename, message, received, total)

                await client.download_media(event.message,
                                            "{0}/{1}.{2}".format(tempFolder, filename, TELEGRAM_DAEMON_TEMP_SUFFIX),
                                            progress_callback=download_callback)
                set_progress(filename, message, 100, 100)
                fh.add(filename)
                with open(finished_hist, 'wb') as f:
                    pickle.dump(fh, f)
                move("{0}/{1}.{2}".format(tempFolder, filename, TELEGRAM_DAEMON_TEMP_SUFFIX),
                     "{0}/{1}".format(downloadFolder, filename))
                await log_reply(message, "{0} ready".format(filename))

                queue.task_done()

                # Check if this was the last download and we should exit
                if not accepting_files and queue.empty() and not in_progress:
                    shutdown_event.set()

            except Exception as e:
                try:
                    await log_reply(message, "Error: {}".format(str(e)))
                except:
                    pass
                print('Queue worker error: ', e)
                queue.task_done()

                # Check if this was the last download and we should exit
                if not accepting_files and queue.empty() and not in_progress:
                    shutdown_event.set()


    async def shutdown_monitor():
        await shutdown_event.wait()
        # Send a final message before shutting down
        entity = await client.get_entity(peerChannel)
        await client.send_message(entity, "All downloads completed. Shutting down.")
        print("All downloads completed. Shutting down.")
        # Disconnect the client which will end the program
        await client.disconnect()


    async def start():
        tasks = []
        loop = asyncio.get_event_loop()
        for i in range(worker_count):
            task = loop.create_task(worker())
            tasks.append(task)

        # Add the shutdown monitor task
        shutdown_task = loop.create_task(shutdown_monitor())
        tasks.append(shutdown_task)

        await sendHelloMessage(client, peerChannel)

        # Run until disconnected or until shutdown is triggered
        try:
            await client.run_until_disconnected()
        finally:
            # Cancel all worker tasks
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


    client.loop.run_until_complete(start())
