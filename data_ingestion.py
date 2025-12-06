#!/usr/bin/env python3
"""
Download ZIPs for participants in a range from the DAIC-WOZ site,
extract only the *_TRANSCRIPT.csv file(s) from each ZIP, save them
to a single output folder, and remove the ZIP content immediately.

Adjust BASE_URL, START_ID, END_ID, and other options as needed.
"""

import os
import re
import requests
import zipfile
import tempfile
import time
import struct
from contextlib import closing

# --------- CONFIG ---------
BASE_URL = "https://dcapswoz.ict.usc.edu/wwwdaicwoz/"  # trailing slash ok
OUT_DIR = "all_transcripts"
START_ID = 300
END_ID = 492   # inclusive
# Max bytes to keep in memory before spooling to disk.
# If you set this high, more is kept in RAM; set low to force disk spooling.
SPOOLED_MAX_BYTES = 10 * 1024 * 1024  # 10 MB (tune as needed)
TIMEOUT = 30  # seconds for HTTP requests
CHUNK_SIZE = 64 * 1024  # 64 KB chunks for faster downloads
# --------------------------

os.makedirs(OUT_DIR, exist_ok=True)
TRANSCRIPT_PATTERN = re.compile(r"_TRANSCRIPT\.csv$", re.IGNORECASE)

def download_range(session, url, start, end=None):
    """Download a specific byte range from a URL."""
    headers = {}
    if end is not None:
        headers['Range'] = f'bytes={start}-{end}'
    else:
        headers['Range'] = f'bytes={start}-'
    resp = session.get(url, headers=headers, timeout=TIMEOUT)
    # Accept both 200 (OK) and 206 (Partial Content) status codes
    if resp.status_code not in (200, 206):
        resp.raise_for_status()
    return resp.content

def extract_transcript_with_range_requests(url, transcript_pattern, session):
    """
    Extract transcript file from ZIP using HTTP Range requests.
    Only downloads the central directory and the transcript file itself.
    """
    # Get file size
    head_resp = session.head(url, timeout=TIMEOUT)
    head_resp.raise_for_status()
    
    if 'bytes' not in head_resp.headers.get('Accept-Ranges', '').lower():
        # Server doesn't support range requests, fall back to full download
        return None
    
    total_size = int(head_resp.headers.get('content-length', 0))
    if total_size == 0:
        return None
    
    # Download last 64KB to find end-of-central-directory
    eocd_size = min(65536, total_size)
    eocd_data = download_range(session, url, total_size - eocd_size)
    
    # Find end-of-central-directory signature (0x06054b50)
    eocd_pos = None
    for i in range(len(eocd_data) - 4, -1, -1):
        if struct.unpack('<I', eocd_data[i:i+4])[0] == 0x06054b50:
            eocd_pos = total_size - eocd_size + i
            break
    
    if eocd_pos is None:
        return None
    
    # Read end-of-central-directory record
    eocd_record = download_range(session, url, eocd_pos, eocd_pos + 22 - 1)
    if len(eocd_record) < 22:
        return None
    
    # Parse EOCD to find central directory location
    cd_size = struct.unpack('<I', eocd_record[12:16])[0]
    cd_offset = struct.unpack('<I', eocd_record[16:20])[0]
    
    # Download central directory
    cd_data = download_range(session, url, cd_offset, cd_offset + cd_size - 1)
    
    # Parse central directory to find transcript file
    transcript_info = None
    pos = 0
    while pos < len(cd_data):
        if pos + 46 > len(cd_data):
            break
        
        # Check signature
        if struct.unpack('<I', cd_data[pos:pos+4])[0] != 0x02014b50:
            break
        
        # Get file info
        filename_len = struct.unpack('<H', cd_data[pos+28:pos+30])[0]
        extra_len = struct.unpack('<H', cd_data[pos+30:pos+32])[0]
        comment_len = struct.unpack('<H', cd_data[pos+32:pos+34])[0]
        local_header_offset = struct.unpack('<I', cd_data[pos+42:pos+46])[0]
        compressed_size = struct.unpack('<I', cd_data[pos+20:pos+24])[0]
        uncompressed_size = struct.unpack('<I', cd_data[pos+24:pos+28])[0]
        
        filename_start = pos + 46
        filename = cd_data[filename_start:filename_start + filename_len].decode('utf-8', errors='ignore')
        
        if transcript_pattern.search(filename):
            # Found transcript file! Download only this file
            # Read local file header to get actual data offset
            local_header = download_range(session, url, local_header_offset, local_header_offset + 30 - 1)
            if len(local_header) >= 30:
                filename_len_local = struct.unpack('<H', local_header[26:28])[0]
                extra_len_local = struct.unpack('<H', local_header[28:30])[0]
                data_offset = local_header_offset + 30 + filename_len_local + extra_len_local
                
                transcript_info = {
                    'filename': filename,
                    'data_offset': data_offset,
                    'compressed_size': compressed_size,
                    'uncompressed_size': uncompressed_size,
                    'compression_method': struct.unpack('<H', local_header[8:10])[0]
                }
                break
        
        pos += 46 + filename_len + extra_len + comment_len
    
    if transcript_info is None:
        return None
    
    # Download only the transcript file data
    data_start = transcript_info['data_offset']
    data_end = data_start + transcript_info['compressed_size'] - 1
    file_data = download_range(session, url, data_start, data_end)
    
    # Decompress if needed (method 0 = stored, 8 = deflated)
    if transcript_info['compression_method'] == 0:
        # Stored (no compression)
        decompressed_data = file_data
    elif transcript_info['compression_method'] == 8:
        # Deflated - need to decompress
        import zlib
        decompressed_data = zlib.decompress(file_data, -zlib.MAX_WBITS)
    else:
        # Unsupported compression
        return None
    
    return (transcript_info['filename'], decompressed_data)

def download_zip_to_tempfile(url, spooled_max_bytes=SPOOLED_MAX_BYTES, session=None):
    """
    Downloads an URL to a SpooledTemporaryFile and returns it (open, at pos 0).
    The temporary file will be in memory until it exceeds spooled_max_bytes,
    then it will be spooled to disk automatically by tempfile.
    Caller must close the returned file when done.
    """
    if session is None:
        session = requests
    
    resp = session.get(url, stream=True, timeout=TIMEOUT)
    resp.raise_for_status()  # Raises HTTPError for bad status codes (4xx, 5xx)
    
    total_size = int(resp.headers.get('content-length', 0))
    downloaded = 0
    start_time = time.time()
    temp = tempfile.SpooledTemporaryFile(max_size=spooled_max_bytes)
    
    print(f"  Downloading ({total_size / (1024*1024):.1f} MB)...", end='', flush=True)
    
    # stream in chunks
    for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
        if chunk:
            temp.write(chunk)
            downloaded += len(chunk)
            
            # Show progress every 5%
            if total_size > 0:
                percent = (downloaded / total_size) * 100
                elapsed = time.time() - start_time
                if elapsed > 0:
                    speed = downloaded / elapsed / (1024 * 1024)  # MB/s
                    print(f"\r  Downloading: {percent:.1f}% ({downloaded/(1024*1024):.1f}/{total_size/(1024*1024):.1f} MB) @ {speed:.1f} MB/s", end='', flush=True)
    
    elapsed = time.time() - start_time
    speed = downloaded / elapsed / (1024 * 1024) if elapsed > 0 else 0
    print(f"\r  Downloaded: {downloaded/(1024*1024):.1f} MB in {elapsed:.1f}s @ {speed:.1f} MB/s")
    
    temp.seek(0)
    return temp

def process_participant(pid, session):
    """
    Download pid_P.zip, extract *_TRANSCRIPT.csv files to OUT_DIR,
    and clean up temp file. Returns True if extracted at least one file.
    """
    # Files are named like "300_P.zip" (underscore, not space)
    zip_url = f"{BASE_URL}{pid}_P.zip"
    
    # Check if transcript already exists
    if os.path.exists(OUT_DIR):
        transcript_files = [f for f in os.listdir(OUT_DIR) if f.startswith(f"{pid}_") and f.endswith("_TRANSCRIPT.csv")]
        if transcript_files:
            print(f"  ✓ Transcript already exists: {transcript_files[0]}")
            return True
    
    try:
        # Quick check if file exists before downloading
        try:
            head_resp = session.head(zip_url, timeout=TIMEOUT)
            if head_resp.status_code == 404:
                print(f"  Skipping {pid}: File not found (404)")
                return False
            if head_resp.status_code != 200:
                print(f"  Skipping {pid}: HTTP {head_resp.status_code}")
                return False
        except requests.RequestException as e:
            # If HEAD fails, try GET anyway (some servers don't support HEAD)
            print(f"  HEAD request failed for {pid}, trying GET: {e}")
        
        # Try to extract using range requests first (much faster!)
        print(f"  Using range requests to extract transcript only...", end='', flush=True)
        start_time = time.time()
        result = extract_transcript_with_range_requests(zip_url, TRANSCRIPT_PATTERN, session)
        
        if result:
            # Success! result is (filename, data)
            transcript_filename, transcript_data = result
            base_name = os.path.basename(transcript_filename)
            out_name = f"{pid}_{base_name}"
            out_path = os.path.join(OUT_DIR, out_name)
            with open(out_path, "wb") as wf:
                wf.write(transcript_data)
            elapsed = time.time() - start_time
            downloaded_kb = len(transcript_data) / 1024
            print(f"\r  ✓ Extracted {transcript_filename} ({downloaded_kb:.1f} KB) in {elapsed:.1f}s")
            return True
        
        # Fallback to full download if range requests don't work
        print(f"\r  Range requests not supported, downloading full ZIP...")
        with closing(download_zip_to_tempfile(zip_url, session=session)) as tmpf:
            # We need to supply a file-like object that zipfile can read.
            try:
                with zipfile.ZipFile(tmpf) as z:
                    names = z.namelist()
                    found = False
                    for name in names:
                        if TRANSCRIPT_PATTERN.search(name):
                            found = True
                            # Construct safe output filename: include pid to avoid collisions
                            base_name = os.path.basename(name)
                            out_name = f"{pid}_{base_name}"
                            out_path = os.path.join(OUT_DIR, out_name)
                            # extract to a temporary path then move (to be safe)
                            with z.open(name) as rf, open(out_path, "wb") as wf:
                                print(f"    Extracting {name} -> {out_path}")
                                # stream-copy
                                for chunk in iter(lambda: rf.read(8192), b""):
                                    wf.write(chunk)
                    if not found:
                        print(f"    No transcript found inside {pid}_P.zip")
                    return found
            except zipfile.BadZipFile:
                print(f"    Error: downloaded file for {pid}_P.zip is not a valid zip.")
                return False
    except requests.HTTPError as e:
        print(f"  Skipping {pid}: HTTP {e.response.status_code} - {e}")
        return False
    except requests.RequestException as e:
        print(f"  Network error for {pid}: {e}")
        return False

def main():
    total_found = 0
    total_processed = 0
    start_time = time.time()
    
    # Use a session for connection reuse (faster)
    session = requests.Session()
    
    try:
        for pid in range(START_ID, END_ID + 1):
            print(f"Processing {pid}...")
            try:
                ok = process_participant(pid, session)
                if ok:
                    total_found += 1
                total_processed += 1
                
                # Show progress summary every 10 files
                if total_processed % 10 == 0:
                    elapsed = time.time() - start_time
                    rate = total_processed / elapsed if elapsed > 0 else 0
                    remaining = (END_ID - START_ID + 1 - total_processed) / rate if rate > 0 else 0
                    print(f"  Progress: {total_processed}/{END_ID - START_ID + 1} processed, {total_found} transcripts found. "
                          f"ETA: {remaining/60:.1f} min")
            except Exception as e:
                print(f"Unexpected error while processing {pid}: {e}")
            # proceed to next pid; only one temp ZIP is kept at a time
    finally:
        session.close()
    
    elapsed = time.time() - start_time
    print(f"\nDone. Transcripts saved in: {os.path.abspath(OUT_DIR)}")
    print(f"Total participants with transcripts extracted: {total_found}")
    print(f"Total time: {elapsed/60:.1f} minutes")

if __name__ == "__main__":
    main()
