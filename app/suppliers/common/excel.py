from pathlib import Path
from zipfile import ZipFile, BadZipFile
from contextlib import contextmanager


@contextmanager
def open_excel_source(source, *, filename: str):
    """Открывает Excel напрямую или единственный Excel в ZIP без распаковки на диск"""

    if Path(filename).suffix.lower() != '.zip':
        yield source
        return

    try:
        with ZipFile(source) as archive:
            excel_files = [
                item
                for item in archive.infolist()
                if not item.is_dir() and Path(item.filename).suffix.lower() in {'.xls', '.xlsx', '.xlsm'}
            ]
            if len(excel_files) != 1:
                raise ValueError(f'в ZIP должен быть ровно один Excel-файл, найдено: {len(excel_files)}')
            excel_file = excel_files[0]
            if excel_file.file_size > 250 * 1024 * 1024:
                raise ValueError('Excel-файл в ZIP превышает 250 МБ')
            with archive.open(excel_file) as file:
                yield file
    except BadZipFile as error:
        raise ValueError('повреждённый ZIP-файл') from error
