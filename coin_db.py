"""Модуль для работы с локальной базой данных по памятным и инвестиционным монетам.

Создаёт и синхронизирует локальную копию каталога монет ЦБ РФ (SQLite),
скачивает изображения монет в img/<год>/ параллельно.

Зависимости: requests, cbr_coins (модуль работы с SOAP-сервисом ЦБ).
"""
from __future__ import annotations

import logging
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter, Retry

import cbr_coins as cw

log = logging.getLogger(__name__)

DB_DEFAULT = Path('coin.db')
IMG_DIR = Path('img')
IMAGE_URL = 'https://cbr.ru/legacy/PhotoStore/img/{name}'
TIMEOUT = 15          # секунд на один HTTP-запрос
MAX_WORKERS = 8       # потоков на скачивание картинок

# Единый источник имён колонок: схема таблицы, INSERT и словарь
# человекочитаемых названий строятся из этого списка. Имена — ровно так,
# как их отдаёт сервис ЦБ, включая их опечатки (autors, weigth, diametr,
# finemetall) — это проверено на живом ответе.
COLUMNS = (
    'cat_num',      # каталожный номер (уникальный)
    'cname',        # название рус.
    'autors',       # авторы (опечатка сервиса)
    'avers',        # аверс
    'revers',       # реверс
    'begindate',    # дата выпуска
    'comment',      # справка
    'sname',        # название серии
    'nc_mintage',   # тираж может меняться ('true'/'false')
    'mintage',      # тираж, шт.
    'quality',      # качество (0..3, см. QUALITY_NAMES)
    'weigth',       # масса общая, г. (опечатка сервиса)
    'thickness',    # толщина, мм
    'diametr',      # диаметр, мм (опечатка сервиса)
    'sq_length',    # длина (прямоугольные монеты)
    'sq_width',     # ширина (прямоугольные монеты)
    'finemetall',   # содержание химически чистого металла не менее, г (опечатка сервиса)
    'nominal',      # код номинала
    'nname',        # номинал (рус)
    'mname',        # металл (рус)
    'tname',        # тип металла (рус)
)

COLUMN_NAMES_RU = {
    'cat_num': 'каталожный номер',
    'cname': 'название рус.',
    'autors': 'авторы',
    'avers': 'аверс',
    'revers': 'реверс',
    'begindate': 'дата выпуска',
    'comment': 'справка',
    'sname': 'название серии',
    'nc_mintage': 'тираж может меняться',
    'mintage': 'тираж, шт.',
    'quality': 'качество',
    'weigth': 'масса общая, г.',
    'thickness': 'толщина, мм',
    'diametr': 'диаметр, мм',
    'sq_length': 'длина',
    'sq_width': 'ширина',
    'finemetall': 'содержание химически чистого металла не менее, г',
    'nominal': 'код номинала',
    'nname': 'номинал (рус)',
    'mname': 'металл (рус)',
    'tname': 'тип металла (рус)',
}

QUALITY_NAMES = {0: 'пруф', 1: 'АЦ', 2: 'БА', 3: 'пруф-лайк'}


def _progress(label: str, done: int, total: int, width: int = 30) -> None:
    """Однострочный прогресс-бар без внешних зависимостей."""
    total = max(total, 1)
    filled = int(width * done / total)
    bar = '#' * filled + ' ' * (width - filled)
    sys.stdout.write(f'\r{label} [{bar}] {done}/{total}')
    if done >= total:
        sys.stdout.write('\n')
    sys.stdout.flush()


def _year_from(date_str: Optional[str]) -> str:
    """Вытаскивает год из даты в формате DD.MM.YYYY или YYYY-MM-DD."""
    date_str = (date_str or '')[:10]
    if '-' in date_str:
        return date_str[:4]
    if '.' in date_str and len(date_str) >= 8:
        return date_str[-4:]
    return date_str[:4] if date_str[:4].isdigit() else ''


# Общая сессия для скачивания картинок: с повторами на сетевые сбои и 5xx.
_session = requests.Session()
_session.mount('https://', HTTPAdapter(max_retries=Retry(
    total=3, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504),
)))


class CoinDb:
    """Класс для работы с локальной базой данных.

    База должна быть создана заранее функцией start(): соединение
    открывается в режиме rw и не создаёт файл с нуля.
    """

    def __init__(self, db_path: Path = DB_DEFAULT):
        db_path = Path(db_path)
        if not db_path.exists():
            raise RuntimeError(
                f'База {db_path} не найдена. Сначала запустите start(db_path=...).'
            )
        try:
            self._connection = sqlite3.connect(f'file:{db_path}?mode=rw', uri=True)
            self._connection.row_factory = sqlite3.Row
        except sqlite3.Error as error:
            raise RuntimeError(f'Не удалось открыть базу {db_path}: {error}')
        self.db_path = db_path
        self.names = COLUMN_NAMES_RU

    # ---- контекстный менеджер ----

    def __enter__(self) -> 'CoinDb':
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        self.close()
        return False

    def close(self) -> None:
        """Явно закрывает соединение."""
        if getattr(self, '_connection', None):
            self._connection.close()
            self._connection = None

    def __repr__(self) -> str:
        return f'CoinDb({self.db_path})'

    # ---- работа с каталогом ----

    def check_kn(self, year=None) -> Tuple[List[str], List[str]]:
        """Сверяет локальную БД с сервисом ЦБ по году и добавляет недостающее.

        Args:
            year: год (int или str). None — текущий год на момент вызова.

        Returns:
            Кортеж (added, failed_images): список добавленных каталожных
            номеров и список сообщений о нескачавшихся картинках.
        """
        if year is None:
            year = datetime.now().year
        year = str(year)

        remote = {i['CatNumber'] for i in cw.search_coin(year)}
        local = set(self._get_kn().get(year, []))
        to_add = sorted(remote - local)
        if not to_add:
            return [], []

        added: List[str] = []
        for idx, kn in enumerate(to_add, 1):
            info = cw.get_monet_detail_info(kn)
            if info.get('cat_num'):
                self._add_line(info)
                added.append(kn)
            else:
                log.warning('Пропущена монета %s: сервис не вернул каталожный номер', kn)
            _progress(f'Запись монет {year}', idx, len(to_add))
        self._connection.commit()

        failed_images = self._download_images(year, to_add)
        return added, failed_images

    def get_coin_info(self, kn: str) -> dict:
        """Возвращает данные монеты из БД одним словарём.

        Args:
            kn: каталожный номер монеты.

        Raises:
            KeyError: если монеты с таким номером нет в БД.
        """
        row = self._connection.execute(
            'SELECT * FROM Coins WHERE cat_num = ?', (kn,)
        ).fetchone()
        if row is None:
            raise KeyError(f'Монета не найдена в БД: {kn}')

        info = {key: value for key, value in dict(row).items() if key != 'id'}
        year = _year_from(info.get('begindate'))
        info['img_a'] = self._img_path(year, f'{kn}.jpg')
        info['img_r'] = self._img_path(year, f'{kn}r.jpg')
        return info

    # ---- приватные методы ----

    def _img_path(self, year: str, filename: str) -> str:
        """Путь к картинке или '', если файл ещё не скачан."""
        if not year:
            return ''
        path = IMG_DIR / year / filename
        return str(path) if path.exists() else ''

    def _add_line(self, info: dict) -> None:
        """Добавляет строку в локальную БД (отсутствующие поля — NULL).

        Данные пишутся без commit'а: транзакция закрывается в check_kn
        после всего года — так вставка пачки работает заметно быстрее.
        """
        placeholders = ', '.join('?' for _ in COLUMNS)
        self._connection.execute(
            f'INSERT OR IGNORE INTO Coins ({", ".join(COLUMNS)}) VALUES ({placeholders})',
            tuple(info.get(col) for col in COLUMNS),
        )

    def _get_kn(self) -> Dict[str, List[str]]:
        """Возвращает словарь {год: [cat_num, ...]} из локальной БД."""
        rows = self._connection.execute(
            'SELECT cat_num, begindate FROM Coins'
        ).fetchall()
        result: Dict[str, List[str]] = {}
        for cat_num, begindate in rows:
            result.setdefault(_year_from(begindate), []).append(cat_num)
        return result

    def _download_one(self, year: str, kn: str) -> List[str]:
        """Скачивает аверс и реверс одной монеты.

        Возвращает список сообщений об ошибках по каждому файлу —
        ошибка на одном файле не мешает скачать второй.
        """
        errors: List[str] = []
        for filename in (f'{kn}.jpg', f'{kn}r.jpg'):
            path = IMG_DIR / year / filename
            if path.exists():
                continue
            try:
                response = _session.get(IMAGE_URL.format(name=filename), timeout=TIMEOUT)
                if response.status_code != 200:
                    errors.append(f'{kn}: HTTP {response.status_code} ({filename})')
                    continue
                path.write_bytes(response.content)
            except requests.RequestException as error:
                errors.append(f'{kn}: {error} ({filename})')
        return errors

    def _download_images(self, year: str, cat_numbers: List[str]) -> List[str]:
        """Параллельно скачивает картинки для списка монет.

        Returns:
            Список сообщений об ошибках (пустой, если всё скачалось).
        """
        year_dir = IMG_DIR / year
        to_download = [
            kn for kn in cat_numbers
            if not (year_dir / f'{kn}.jpg').exists() or not (year_dir / f'{kn}r.jpg').exists()
        ]
        if not to_download:
            return []

        year_dir.mkdir(parents=True, exist_ok=True)
        errors: List[str] = []
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {
                pool.submit(self._download_one, year, kn): kn
                for kn in to_download
            }
            for done, future in enumerate(as_completed(futures), 1):
                errors.extend(future.result())
                _progress(f'Скачивание изображений {year}', done, len(to_download))
        return errors


def start(year_begin: int, db_path: Path = DB_DEFAULT) -> None:
    """Создаёт базу и заполняет её с года year_begin по текущий.

    Каталожные номера идут с 1992 года. Повторные запуски не создают
    дубликатов (уникальный индекс на cat_num); после первого заполнения
    обновляйте базу через CoinDb(db_path).check_kn().
    """
    db_path = Path(db_path)
    connection = sqlite3.connect(db_path)
    try:
        columns = ', '.join(f'{col} TEXT' for col in COLUMNS)
        connection.execute(f'''
            CREATE TABLE IF NOT EXISTS Coins (
                id INTEGER PRIMARY KEY,
                {columns},
                UNIQUE (cat_num)
            )
        ''')
    finally:
        connection.close()

    print(f'База данных {db_path} готова, заполняем...')
    with CoinDb(db_path) as db:
        current_year = datetime.now().year
        for year in range(year_begin, current_year + 1):
            print(f'\n{year} год')
            added, failed = db.check_kn(year)
            for msg in failed:
                print(f'Не удалось скачать: {msg}')
            print(f'Добавлено монет: {len(added)}')
    print('Готово')
