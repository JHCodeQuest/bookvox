#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# bookvox - A program to convert e-books into audiobooks using
# Kokoro-82M model for high-quality text-to-speech synthesis.
# by Claudio Santini 2025 - https://claudio.uk
import ctypes
import hashlib
import json
import os
import tempfile

import torch.cuda
import spacy
import ebooklib
import soundfile
import numpy as np
import time
import shutil
import subprocess
import platform
import re
from io import StringIO
from types import SimpleNamespace
from urllib.parse import unquote
from tabulate import tabulate
from pathlib import Path
from string import Formatter
from bs4 import BeautifulSoup
from kokoro import KPipeline
from ebooklib import epub
from pick import pick

sample_rate = 24000


def load_spacy():
    if not spacy.util.is_package("xx_ent_wiki_sm"):
        print("Downloading Spacy model xx_ent_wiki_sm...")
        spacy.cli.download("xx_ent_wiki_sm")


def set_espeak_library():
    """Use Misaki's bundled eSpeak library, unless an override is supplied."""
    import espeakng_loader
    from phonemizer.backend.espeak.wrapper import EspeakWrapper

    library = os.environ.get('ESPEAK_LIBRARY')
    if library:
        path = Path(library).expanduser()
        if not path.is_file():
            raise RuntimeError(
                f"ESPEAK_LIBRARY points to a missing file: {library}. "
                "Set it to an eSpeak NG library or remove the override."
            )
        try:
            ctypes.CDLL(str(path.resolve()))
        except OSError as error:
            raise RuntimeError(
                f"ESPEAK_LIBRARY points to a library that cannot be loaded: {library} ({error}). "
                "Set it to a valid eSpeak NG library or remove the override."
            ) from None
        EspeakWrapper.set_library(str(path.resolve()))
    else:
        EspeakWrapper.set_library(espeakng_loader.get_library_path())

    print('Using espeak library:', EspeakWrapper.library())


def main(file_path, voice, pick_manually, speed, output_folder='.',
         max_chapters=None, max_sentences=None, selected_chapters=None, post_event=None, overwrite=None):
    """Convert a book; return False when audiobook replacement is declined."""
    if post_event: post_event('CORE_STARTED')
    # The GUI requires an m4b; its worker reports exceptions through CORE_FAILED.
    if post_event and shutil.which('ffmpeg') is None:
        raise RuntimeError('ffmpeg not found. Install FFmpeg and make it available on PATH, then try again.')
    if output_folder != '.':
        Path(output_folder).mkdir(parents=True, exist_ok=True)
    final_m4b = audiobook_path(output_folder, file_path)
    if not confirm_overwrite(final_m4b, overwrite):
        print(f'Not overwriting {final_m4b}. Pick a different output folder, or confirm the overwrite.')
        return False
    load_spacy()

    filename = Path(file_path).name

    book = epub.read_epub(file_path)
    meta_title = book.get_metadata('DC', 'title')
    title = meta_title[0][0] if meta_title else ''
    meta_creator = book.get_metadata('DC', 'creator')
    creator = meta_creator[0][0] if meta_creator else ''

    cover_maybe = find_cover(book)
    cover_image = cover_maybe.get_content() if cover_maybe else b""
    if cover_maybe:
        print(f'Found cover image {cover_maybe.file_name} in {cover_maybe.media_type} format')

    document_chapters = find_document_chapters_and_extract_texts(book)
    toc_titles = find_toc_titles(book)

    if not selected_chapters:
        if pick_manually is True:
            selected_chapters = pick_chapters(document_chapters)
        else:
            selected_chapters = find_good_chapters(document_chapters)
    print_selected_chapters(document_chapters, selected_chapters)
    texts = [c.extracted_text for c in selected_chapters]

    has_ffmpeg = shutil.which('ffmpeg') is not None
    if not has_ffmpeg:
        print('\033[91m' + 'ffmpeg not found. Please install ffmpeg to create mp3 and m4b audiobook files.' + '\033[0m')

    intro = f'{title} – {creator}.\n\n'  # narrated before chapter 1
    stats = SimpleNamespace(
        total_chars=sum(map(len, texts)),  # the intro is counted here only when actually narrated, so a resumed run can still reach 100
        processed_chars=0,
        chars_per_sec=500 if torch.cuda.is_available() else 50)
    print('Started at:', time.strftime('%H:%M:%S'))
    print(f'Total characters: {stats.total_chars:,}')
    print('Total words:', len(' '.join(texts).split()))
    eta = strfdelta((stats.total_chars - stats.processed_chars) / stats.chars_per_sec)
    print(f'Estimated time remaining (assuming {stats.chars_per_sec} chars/sec): {eta}')
    set_espeak_library()
    pipeline = KPipeline(lang_code=voice[0])  # a for american or b for british etc.

    chapter_wav_files = []
    chapter_titles = {}
    for i, chapter in enumerate(selected_chapters, start=1):
        if max_chapters and i > max_chapters: break
        text = chapter.extracted_text
        if len(text.strip()) < 10:
            print(f'Skipping empty chapter {i}')
            continue
        if i == 1:
            text = intro + text
        xhtml_file_name = chapter.get_name().replace(' ', '_').replace('/', '_').replace('\\', '_')
        chapter_wav_path = Path(output_folder) / f'{Path(filename).stem}_chapter_{i}_{voice}_{xhtml_file_name}.wav'
        chapter_wav_files.append(chapter_wav_path)
        chapter_titles[chapter_wav_path] = toc_titles.get(chapter.get_name())
        fingerprint_path = chapter_wav_path.with_suffix('.wav.sha256')
        fingerprint = hashlib.sha256(json.dumps(
            [text, voice, speed, max_sentences, sample_rate], ensure_ascii=False).encode('utf-8')).hexdigest()
        try:
            saved_fingerprint = fingerprint_path.read_text(encoding='ascii')
        except (OSError, UnicodeError):
            saved_fingerprint = None
        if chapter_wav_path.exists() and saved_fingerprint == fingerprint:
            print(f'Audio inputs for chapter {i} match. Reusing existing audio')
            stats.processed_chars += len(chapter.extracted_text)
            if post_event:
                post_event('CORE_CHAPTER_FINISHED', chapter_index=chapter.chapter_index)
            continue
        # Invalidate before writing audio so an interrupted replacement cannot be reused.
        fingerprint_path.unlink(missing_ok=True)
        if i == 1:
            # add intro text (counted into the total only when actually narrated, so a resumed run can still reach 100)
            stats.total_chars += len(intro)
        start_time = time.time()
        if post_event: post_event('CORE_CHAPTER_STARTED', chapter_index=chapter.chapter_index)
        audio_segments = gen_audio_segments(
            pipeline, text, voice, speed, stats, post_event=post_event, max_sentences=max_sentences)
        if audio_segments:
            final_audio = np.concatenate(audio_segments)
            soundfile.write(chapter_wav_path, final_audio, sample_rate)
            fingerprint_path.write_text(fingerprint, encoding='ascii')
            end_time = time.time()
            delta_seconds = end_time - start_time
            chars_per_sec = len(text) / delta_seconds
            print('Chapter written to', chapter_wav_path)
            if post_event: post_event('CORE_CHAPTER_FINISHED', chapter_index=chapter.chapter_index)
            print(f'Chapter {i} read in {delta_seconds:.2f} seconds ({chars_per_sec:.0f} characters per second)')
        else:
            print(f'Warning: No audio generated for chapter {i}')
            chapter_wav_files.remove(chapter_wav_path)

    if has_ffmpeg:
        with tempfile.TemporaryDirectory(prefix='bookvox_') as work:
            chapters_path = create_index_file(title, creator, chapter_wav_files, work, chapter_titles)
            create_m4b(chapter_wav_files, filename, cover_image, output_folder, chapters_path, overwrite=True)
        if post_event: post_event('CORE_FINISHED')


def find_cover(book):
    def is_image(item):
        return item is not None and item.media_type.startswith('image/')

    for item in book.get_items_of_type(ebooklib.ITEM_COVER):
        if is_image(item):
            return item

    # https://idpf.org/forum/topic-715
    for meta in book.get_metadata('OPF', 'cover'):
        if is_image(item := book.get_item_with_id(meta[1]['content'])):
            return item

    if is_image(item := book.get_item_with_id('cover')):
        return item

    for item in book.get_items_of_type(ebooklib.ITEM_IMAGE):
        if 'cover' in item.get_name().lower() and is_image(item):
            return item

    return None


def print_selected_chapters(document_chapters, chapters):
    ok = 'X' if platform.system() == 'Windows' else '✅'
    print(tabulate([
        [i, c.get_name(), len(c.extracted_text), ok if c in chapters else '', chapter_beginning_one_liner(c)]
        for i, c in enumerate(document_chapters, start=1)
    ], headers=['#', 'Chapter', 'Text Length', 'Selected', 'First words']))

def split_long_sentence(text, max_length=400):
    """Split a long sentence around the 500 chars, picking the first whitespace after the 500th character. """
    if len(text) <= max_length:
        return [text]
    parts = []
    while len(text) > max_length:
        split_index = text.rfind(' ', 0, max_length)
        if split_index == -1:
            split_index = max_length
        parts.append(text[:split_index].strip())
        text = text[split_index:].strip()
    if text:
        parts.append(text)
    return parts


def compute_progress(stats):
    """Return overall progress in whole percent, never above 100."""
    return min(100, stats.processed_chars * 100 // stats.total_chars)


def gen_audio_segments(pipeline, text, voice, speed, stats=None, max_sentences=None, post_event=None):
    nlp = spacy.load('xx_ent_wiki_sm')
    nlp.add_pipe('sentencizer')
    audio_segments = []
    doc = nlp(text)
    lang_code = voice[0]

    if lang_code in 'ab':
        sentences = [s.text for s in doc.sents]
    else:
        # For non-english languages, Kokoro truncates long sentences, so we split them manually
        sentences = []
        for sent in list(doc.sents):
            if len(sent.text) > 400:
                print(f'Warning: Sentence too long ({len(sent.text)} chars), splitting into smaller sentences.')
                sents = split_long_sentence(sent.text, 400)
                sentences.extend(sents)
            else:
                sentences.append(sent.text)

    for i, sent_text in enumerate(sentences):
        if max_sentences and i > max_sentences: break
        for gs, ps, audio in pipeline(sent_text, voice=voice, speed=speed, split_pattern=r'\n\n\n'):
            audio_segments.append(audio)
        if stats:
            stats.processed_chars += len(sent_text)
            stats.progress = compute_progress(stats)
            stats.eta = strfdelta((stats.total_chars - stats.processed_chars) / stats.chars_per_sec)
            if post_event: post_event('CORE_PROGRESS', stats=stats)
            print(f'Estimated time remaining: {stats.eta}')
            print('Progress:', f'{stats.progress}%\n')
    return audio_segments


def gen_text(text, voice='af_heart', output_file='text.wav', speed=1, play=False):
    lang_code = voice[:1]
    pipeline = KPipeline(lang_code=lang_code, repo_id='hexgrad/Kokoro-82M')
    load_spacy()
    audio_segments = gen_audio_segments(pipeline, text, voice=voice, speed=speed);
    final_audio = np.concatenate(audio_segments)
    soundfile.write(output_file, final_audio, sample_rate)
    if play:
        subprocess.run(['ffplay', '-autoexit', '-nodisp', output_file])


def find_document_chapters_and_extract_texts(book):
    """Returns every chapter that is an ITEM_DOCUMENT and enriches each chapter with extracted_text."""
    document_chapters = []
    for chapter in book.get_items():
        if chapter.get_type() != ebooklib.ITEM_DOCUMENT:
            continue
        xml = chapter.get_body_content()
        soup = BeautifulSoup(xml, features='lxml')
        chapter.extracted_text = ''
        html_content_tags = ['title', 'p', 'h1', 'h2', 'h3', 'h4', 'li']
        for text in [c.text.strip() for c in soup.find_all(html_content_tags) if c.text]:
            if not text.endswith('.'):
                text += '.'
            chapter.extracted_text += text + '\n'
        document_chapters.append(chapter)
    for i, c in enumerate(document_chapters):
        c.chapter_index = i  # this is used in the UI to identify chapters
    return document_chapters


def is_chapter(c):
    name = c.get_name().lower()
    has_min_len = len(c.extracted_text) > 100
    title_looks_like_chapter = bool(
        'chapter' in name.lower()
        or re.search(r'part_?\d{1,3}', name)
        or re.search(r'split_?\d{1,3}', name)
        or re.search(r'ch_?\d{1,3}', name)
        or re.search(r'chap_?\d{1,3}', name)
    )
    return has_min_len and title_looks_like_chapter


def chapter_beginning_one_liner(c, chars=20):
    s = c.extracted_text[:chars].strip().replace('\n', ' ').replace('\r', ' ')
    return s + '…' if len(s) > 0 else ''


def find_good_chapters(document_chapters):
    chapters = [c for c in document_chapters if c.get_type() == ebooklib.ITEM_DOCUMENT and is_chapter(c)]
    if len(chapters) == 0:
        print('Not easy to recognize the chapters, defaulting to all non-empty documents.')
        chapters = [c for c in document_chapters if c.get_type() == ebooklib.ITEM_DOCUMENT and len(c.extracted_text) > 10]
    return chapters


def pick_chapters(chapters):
    # Display the document name, the length and first 50 characters of the text
    chapters_by_names = {
        f'{c.get_name()}\t({len(c.extracted_text)} chars)\t[{chapter_beginning_one_liner(c, 50)}]': c
        for c in chapters}
    title = 'Select which chapters to read in the audiobook'
    ret = pick(list(chapters_by_names.keys()), title, multiselect=True, min_selection_count=1)
    selected_chapters_out_of_order = [chapters_by_names[r[0]] for r in ret]
    selected_chapters = [c for c in chapters if c in selected_chapters_out_of_order]
    return selected_chapters


def strfdelta(tdelta, fmt='{D:02}d {H:02}h {M:02}m {S:02}s'):
    remainder = int(tdelta)
    f = Formatter()
    desired_fields = [field_tuple[1] for field_tuple in f.parse(fmt)]
    possible_fields = ('W', 'D', 'H', 'M', 'S')
    constants = {'W': 604800, 'D': 86400, 'H': 3600, 'M': 60, 'S': 1}
    values = {}
    for field in possible_fields:
        if field in desired_fields and field in constants:
            values[field], remainder = divmod(remainder, constants[field])
    return f.format(fmt, **values)


def concat_wavs_with_ffmpeg(chapter_files, output_folder, filename):
    wav_list_txt = Path(output_folder) / f'{Path(filename).stem}_wav_list.txt'
    with open(wav_list_txt, 'w') as f:
        for wav_file in chapter_files:
            # ffmpeg's concat demuxer resolves relative entries against the list file's folder,
            # so a relative output folder would be applied twice. Use absolute paths.
            # In ffmpeg's quoted list, a literal ' is written as '\'' (close quote, escaped quote, reopen).
            quoted = str(Path(wav_file).resolve()).replace("'", "'\\''")
            f.write(f"file '{quoted}'\n")
    concat_file_path = Path(output_folder) / f'{Path(filename).stem}.tmp.mp4'
    # Use ffmpeg's built-in AAC encoder: libfdk_aac is non-free and missing from most ffmpeg builds.
    proc = subprocess.run([
        'ffmpeg', '-hide_banner', '-y', '-f', 'concat', '-safe', '0', '-i', wav_list_txt,
        '-c:a', 'aac',
        '-b:a', '192k',
        concat_file_path])
    Path(wav_list_txt).unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f'ffmpeg failed to concatenate chapter audio (exit code {proc.returncode})')
    return concat_file_path


def audiobook_path(folder, file_path):
    """The final .m4b file a conversion of file_path into folder produces."""
    return Path(folder) / f'{Path(file_path).stem}.m4b'


def create_m4b(chapter_files, filename, cover_image, output_folder, chapters_txt_path=None, overwrite=None):
    final_filename = audiobook_path(output_folder, filename)
    if not confirm_overwrite(final_filename, overwrite):
        return False
    chapters_txt_path = Path(chapters_txt_path or Path(output_folder) / "chapters.txt")
    print('Creating M4B file...')

    # Stage on the destination filesystem so a failed encode cannot damage the old audiobook.
    with tempfile.TemporaryDirectory(prefix='bookvox_', dir=output_folder) as work:
        concat_file_path = concat_wavs_with_ffmpeg(chapter_files, work, filename)
        staged_filename = Path(work) / 'audiobook.m4b'
        if cover_image:
            cover_file_path = Path(work) / 'cover'
            with open(cover_file_path, 'wb') as f:
                f.write(cover_image)
            cover_image_args = [
                '-i', f'{cover_file_path}',
                '-map', '2:v',  # Map cover image
                '-disposition:v', 'attached_pic',  # Ensure cover is embedded
                '-c:v', 'copy',  # Keep cover unchanged
            ]
        else:
            cover_image_args = []

        proc = subprocess.run([
            'ffmpeg',
            '-hide_banner',  # Keep ffmpeg's build banner out of the terminal; errors still go to stderr
            '-y',  # Overwrite output

            '-i', f'{concat_file_path}',  # Input audio
            '-i', f'{chapters_txt_path}',  # Input chapters
            *cover_image_args,  # Cover image (if provided)

            '-map', '0:a',  # Map audio
            '-c:a', 'aac',  # Convert to AAC
            '-b:a', '64k',  # Reduce bitrate for smaller size

            '-map_metadata', '1', # Map metadata

            '-f', 'mp4',  # Output as M4B
            f'{staged_filename}'  # Output file
        ])
        if proc.returncode != 0:
            raise RuntimeError(f'ffmpeg failed to create the m4b (exit code {proc.returncode})')
        os.replace(staged_filename, final_filename)
    print(f'{final_filename} created. Enjoy your audiobook.')
    print('Feel free to delete the intermediary .wav chapter files, the .m4b is all you need.')


def confirm_overwrite(final_filename, overwrite=None):
    """True when the audiobook may be written: never blocks for a non-existing file,
    always allows an explicit overwrite, asks on the console otherwise."""
    final_filename = Path(final_filename)
    if not final_filename.exists() or overwrite:
        return True
    if overwrite is False:
        return False
    try:
        return input(f'{final_filename} already exists. Overwrite it? [y/N] ').strip().lower() in ('y', 'yes')
    except EOFError:
        return False


def probe_duration(file_name):
    args = ['ffprobe', '-i', file_name, '-show_entries', 'format=duration', '-v', 'quiet', '-of', 'default=noprint_wrappers=1:nokey=1']
    proc = subprocess.run(args, capture_output=True, text=True, check=True)
    return float(proc.stdout.strip())


def find_toc_titles(book):
    """Map each chapter's file name to its title in the epub's table of contents."""
    titles = {}

    def walk(entries):
        for entry in entries:
            if isinstance(entry, (tuple, list)):
                walk(entry)
            else:
                title = ' '.join((getattr(entry, 'title', '') or '').split())
                href = unquote((getattr(entry, 'href', '') or '').split('#')[0])  # ebooklib decodes chapter names, not TOC links
                if title and href:
                    titles.setdefault(href, title)

    # ebooklib returns a bare Link (not a list) when the TOC has a single entry
    walk(book.toc if isinstance(book.toc, (tuple, list)) else [book.toc])
    return titles


def escape_ffmetadata(text):
    """ffmpeg's metadata file needs = ; # backslash and newline escaped with a backslash."""
    return ''.join('\\' + c if c in '=;#\\\n' else c for c in text)


def create_index_file(title, creator, chapter_mp3_files, output_folder, chapter_titles=None):
    chapter_titles = chapter_titles or {}
    fd, chapters_path = tempfile.mkstemp(prefix='chapters_', suffix='.txt', dir=output_folder)
    os.close(fd)
    # newline="\n": on Windows text mode would write \r\n, and the backslash that escapes a newline would escape the \r instead
    with open(chapters_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(f";FFMETADATA1\ntitle={escape_ffmetadata(title)}\nartist={escape_ffmetadata(creator)}\n\n")
        start = 0
        for i, c in enumerate(chapter_mp3_files, start=1):
            duration = probe_duration(c)
            end = start + (int)(duration * 1000)
            chapter_title = escape_ffmetadata(chapter_titles.get(c) or f'Chapter {i}')
            f.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={start}\nEND={end}\ntitle={chapter_title}\n\n")
            start = end
    return Path(chapters_path)


def unmark_element(element, stream=None):
    """auxiliarry function to unmark markdown text"""
    if stream is None:
        stream = StringIO()
    if element.text:
        stream.write(element.text)
    for sub in element:
        unmark_element(sub, stream)
    if element.tail:
        stream.write(element.tail)
    return stream.getvalue()


def unmark(text):
    """Unmark markdown text"""
    Markdown.output_formats["plain"] = unmark_element  # patching Markdown
    __md = Markdown(output_format="plain")
    __md.stripTopLevelTags = False
    return __md.convert(text)
