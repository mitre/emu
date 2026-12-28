"""The part of pyminizip that the decrypt scripts of the emulation library use, done with Python's own zip reader."""
import os
import zipfile
import zlib


def uncompress(source, password, folder, without_path):
    """Unpack a zip file into the folder.

    A file that is there already with the same content is left as it is: the scripts run at every start of the server,
    and Python needs about a second for one or two megabytes with a password.
    """
    if without_path:
        raise NotImplementedError('Files can only be unpacked with their folders.')
    with zipfile.ZipFile(source) as archive:
        for entry in archive.infolist():
            if not _is_unpacked(entry, os.path.join(folder, entry.filename)):
                archive.extract(entry, folder, password.encode())


def _is_unpacked(entry, path):
    """Tell if a file of the archive has been unpacked before, by its size and checksum.

    :param entry: ZipInfo of the file
    :param path: where it would be unpacked
    """
    if not os.path.isfile(path) or os.path.getsize(path) != entry.file_size:
        return False
    checksum = 0
    with open(path, 'rb') as f:
        while part := f.read(1024 * 1024):
            checksum = zlib.crc32(part, checksum)
    return checksum == entry.CRC
