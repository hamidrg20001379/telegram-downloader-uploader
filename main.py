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

    # Create buttons
    buttons = [
        [Button.inline("End List", b"endlist")],
        [Button.inline("Status", b"status"), Button.inline("List Files", b"list"),
         Button.inline("Latest Files", b"latest"), Button.inline("Clean Temp", b"clean")]
    ]

    await client.send_message(entity, "Telegram Download Daemon " + TDD_VERSION + " using Telethon " + __version__)
    await client.send_message(
        entity,
        "Hi! Ready for your files! Click 'End List' button when you're done adding files.",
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
    match = re.fullmatch(r"(\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)((?:[dzx]){0,3})", normalized)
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
    if "x" in suffix_chars and ("d" in suffix_chars or "z" in suffix_chars):
        return None, None

    action = {
        "upload": "x" not in suffix_chars,
        "delete": "d" in suffix_chars or "x" in suffix_chars,
        "zip": "z" in suffix_chars,
    }
    return selected_indexes, action


def delete_local_file(file_path):
    with open(file_path, "wb") as file_handle:
        file_handle.truncate(0)
    os.remove(file_path)


def build_zip_path(base_folder):
    zip_name = "selected_{0}.zip".format(datetime.datetime.now(datetime.UTC).strftime("%Y%m%d_%H%M%S"))
    return path.join(base_folder, zip_name)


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
    prompt += (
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
        prompt = "Tap a button for single-file upload, or use text commands.\n\n" + prompt
    return prompt


with TelegramClient(getSession(), api_id, api_hash,
                    proxy=proxy).start() as client:
    saveSession(client.session)

    queue = asyncio.Queue()
    peerChannel = PeerChannel(channel_id)

    # Flag to control accepting new files
    accepting_files = True
    shutdown_event = asyncio.Event()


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
                buttons = [
                    [Button.inline(relative_path[:60], "uploadsel:{0}:{1}".format(selection_token, index).encode())]
                    for index, (relative_path, _) in enumerate(latest_options)
                ]
                buttons.append([Button.inline("Cancel", "uploadcancel:{0}".format(selection_token).encode())])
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
                                "Invalid selection. Use numbers between 1 and {0}, optionally with suffix d/x/z.".format(
                                    len(pending_text_options)
                                )
                            )
                            return

                        selected_files = [pending_text_options[index] for index in selected_indexes]
                        missing_files = [relative_path for relative_path, file_path in selected_files if not path.exists(file_path)]
                        if missing_files:
                            await event.reply(
                                "Some selected files no longer exist:\n{0}\nPlease search again.".format(
                                    "\n".join(missing_files)
                                )
                            )
                            pending_upload_text_options.pop(chat_key, None)
                            return

                        if selection_action["delete"] and not selection_action["upload"]:
                            for relative_path, file_path in selected_files:
                                delete_local_file(file_path)
                            await event.reply("Deleted local file(s):\n{0}".format(
                                "\n".join([relative_path for relative_path, _ in selected_files])
                            ))
                            pending_upload_text_options.pop(chat_key, None)
                            return

                        if selection_action["zip"]:
                            zip_path = build_zip_path(tempFolder)
                            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_file:
                                for relative_path, file_path in selected_files:
                                    arcname = path.basename(relative_path)
                                    zip_file.write(file_path, arcname=arcname)

                            await event.reply("Uploading zip {0} ...".format(path.basename(zip_path)))
                            await client.send_file(
                                peerChannel,
                                zip_path,
                                caption="Requested zip upload: {0}".format(path.basename(zip_path))
                            )
                            os.truncate(zip_path,0)
                            os.remove(zip_path)

                            if selection_action["delete"]:
                                for _, file_path in selected_files:
                                    delete_local_file(file_path)
                                await event.reply("Uploaded zip and deleted selected local files.")
                            else:
                                await event.reply("Uploaded zip for selected files.")
                            pending_upload_text_options.pop(chat_key, None)
                            return

                        for relative_path, file_path in selected_files:
                            await event.reply("Uploading {0} ...".format(path.basename(file_path)))
                            await client.send_file(
                                peerChannel,
                                file_path,
                                caption="Requested upload: {0}".format(path.basename(file_path))
                            )
                            if selection_action["delete"]:
                                delete_local_file(file_path)

                        if selection_action["delete"]:
                            await event.reply("Uploaded and deleted selected local files.")
                        else:
                            await event.reply("Uploaded selected files.")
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
                        buttons = [
                            [Button.inline(relative_path[:60], "uploadsel:{0}:{1}".format(selection_token, index).encode())]
                            for index, (relative_path, _) in enumerate(latest_options)
                        ]
                        buttons.append([Button.inline("Cancel", "uploadcancel:{0}".format(selection_token).encode())])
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
                        buttons = [
                            [Button.inline(relative_path[:60], "uploadsel:{0}:{1}".format(selection_token, index).encode())]
                            for index, (relative_path, _) in enumerate(matching_files)
                        ]
                        buttons.append([Button.inline("Cancel", "uploadcancel:{0}".format(selection_token).encode())])
                        output = build_selection_prompt(matching_files)
                        await event.reply(output, buttons=buttons)
                        return

                    # Create buttons for the help message
                    buttons = [
                        [Button.inline("End List", b"endlist")],
                        [Button.inline("Status", b"status"), Button.inline("List Files", b"list"),
                         Button.inline("Latest Files", b"latest"), Button.inline("Clean Temp", b"clean")]
                    ]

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
