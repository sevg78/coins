"""
Модуль для работы с локальной базой данных по памятным и инвестиционным монетам.

Создаёт и синхронизирует локальную копию каталога монет ЦБ РФ (SQLite),
скачивает изображения монет в img/<год>/ параллельно.

Зависимости: requests, cbr_coins (модуль работы с SOAP-сервисом ЦБ).
"""

import sqlite3
import os
import sys
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import cbr_coins as cw

DB_DEFAULT = 'coin.db'
IMG_DIR = 'img'
TIMEOUT = 15          # секунд на HTTP-запрос
MAX_WORKERS = 8       # потоков на скачивание картинок

# Единый источник имён колонок: схема таблицы, INSERT и словарь
# человекочитаемых названий генерируются из этого списка.
COLUMNS = (
    'cat_num',      # каталожный номер (уникальный)
    'cname',        # название рус.
    'authors',      # авторы
    'avers',        # аверс
    'revers',       # реверс
    'begindate',    # дата выпуска
    'comment',      # справка
    'prefix',       # префикс
    'sname',        # название серии
    'nc_mintage',   # тираж может меняться
    'mintage',      # тираж, шт.
    'quality',      # качество
    'weight',       # масса общая, г.
    'sq_length',    # длина
    'sq_width',     # ширина
    'thickness',    # толщина, мм
    'diameter',     # диаметр, мм
    'fine_metal',   # содержание химически чистого металла не менее, г
    'history_note', # историко-тематическая справка
    'nominal',      # код номинала
    'nname',        # номинал (рус)
    'mname',        # металл (рус)
    'tname',        # тип металла (рус)
)

COLUMN_NAMES_RU = {
    'cat_num': 'каталожный номер',
    'cname': 'название рус.',
    'authors': 'авторы',
    'avers': 'аверс',
    'revers': 'реверс',
    'begindate': 'дата выпуска',
    'comment': 'справка',
    'prefix': 'префикс',
    'sname': 'название серии',
    'nc_mintage': 'тираж может меняться',
    'mintage': 'тираж, шт.',
    'quality': 'качество',
    'weight': 'масса общая, г.',
    'sq_length': 'длина',
    'sq_width': 'ширина',
    'thickness': 'толщина, мм',
    'diameter': 'диаметр, мм',
    'fine_metal': 'содержание химически чистого металла не менее, г',
    'history_note': 'историко-тематическая справка',
    'nominal': 'код номинала',
    'nname': 'номинал (рус)',
    'mname': 'металл (рус)',
    'tname': 'тип металла (рус)',
}

QUALITY_NAMES = {0: 'пруф', 1: 'АЦ', 2: 'БА', 3: 'пруф-лайк'}

# Поле, по которому гарантированно определяем монету
KEY_FIELD = 'cat_num'


def _progress(label: str, done: int, total: int, width: int = 30) -> None:
    """Однострочный прогресс-бар без внешних зависимостей."""
    total = max(total, 1)
    filled = int(width * done / total)
    bar = '#' * filled + ' ' * (width - filled)
    sys.stdout.write(f'\r{label} [{bar}] {done}/{total}')
    if done >= total:
        sys.stdout.write('\n')
    sys.stdout.flush()


def _year_from(date_str: str) -> str:
    """Вытаскивает год из даты в формате DD.MM.YYYY или YYYY-MM-DD."""
    date_str = (date_str or '')[:10]
    if '-' in date_str:
        return date_str[:4]
    if '.' in date_str and len(date_str) >= 8:
        return date_str[-4:]
    return date_str[:4] if date_str[:4].isdigit() else ''


class CoinDb:
    """Класс для работы с локальной базой данных.

    База должна быть создана заранее функцией start(): соединение
    открывается в режиме rw и не создаёт файл с нуля.
    """

    def __init__(self, db_path=DB_DEFAULT):
        if not os.path.exists(db_path):
            raise RuntimeError(
                f'База {db_path} не найдена. Сначала запустите start(db_path=...).'
            )
        try:
            self.connection = sqlite3.connect(
                f'file:{db_path}?mode=rw', uri=True
            )
            self.cursor = self.connection.cursor()
        except sqlite3.Error as error:
            raise RuntimeError(f'Не удалось открыть базу {db_path}: {error}')
        self.db_path = db_path
        self.names = COLUMN_NAMES_RU

    # ---- контекстный менеджер ----

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    def close(self):
        """Явно закрывает соединение."""
        if getattr(self, 'connection', None):
            self.connection.close()
            self.connection = None

    def __repr__(self):
        return f'CoinDb({self.db_path})'

    # ---- работа с каталогом ----

    def check_kn(self, year=None):
        """Сверяет локальную БД с сервисом ЦБ по году и добавляет недостающее.

        Args:
            year: год (int или str). None — текущий год на момент вызова.

        Returns:
            Кортеж (added, failed_images): список добавленных каталожных
            номеров и список номеров, для которых не скачались картинки.
        """
        if year is None:
            year = str(datetime.now().year)
        year = str(year)

        new_numbers = {i['CatNumber'] for i in cw.search_coin(year)}
        old_numbers = set(self._get_kn().get(year, []))
        to_add = sorted(new_numbers - old_numbers)

        if not to_add:
            return [], []

        added = []
        failed_images = []
        for idx, kn in enumerate(to_add, 1):
            info = cw.get_monet_detail_info(kn)
            if info.get(KEY_FIELD):
                self._add_line(info)
                added.append(kn)
            else:
                print(f'\nПропущена монета {kn}: сервис не вернул каталожный номер')
            _progress(f'Запись монет {year}', idx, len(to_add))

        failed_images = self._download_images(year, to_add)
        return added, failed_images

    def get_coin_info(self, kn):
        """Загружает данные монеты в атрибуты объекта.

        Args:
            kn: каталожный номер монеты.

        Raises:
            KeyError: если монеты с таким номером нет в БД.
        """
        self.cursor.execute('SELECT * FROM Coins WHERE cat_num = ?', (kn,))
        row = self.cursor.fetchone()
        if row is None:
            raise KeyError(f'Монета не найдена в БД: {kn}')

        for column, value in zip([c[0] for c in self.cursor.description], row):
            if column != 'id':
                print(column, value)
                setattr(self, column, value)

        year = _year_from(self.begindate)
        self.img_a = self._img_path(year, f'{kn}.jpg')
        self.img_r = self._img_path(year, f'{kn}r.jpg')
        return self

    # ---- приватные методы ----

    def _img_path(self, year, filename):
        """Путь к картинке или '', если файл ещё не скачан."""
        if not year:
            return ''
        path = os.path.join(IMG_DIR, year, filename)
        return path if os.path.exists(path) else ''

    def _add_line(self, x):
        """Сохраняет строку в локальной БД (отсутствующие поля — NULL)."""
        placeholders = ', '.join('?' for _ in COLUMNS)
        self.cursor.execute(
            f'INSERT INTO Coins ({", ".join(COLUMNS)}) VALUES ({placeholders})',
            tuple(x.get(col) for col in COLUMNS),
        )
        self.connection.commit()

    def _confirm_kn(self, kn):
        """Проверяет наличие монеты в локальной БД (быстрый SQL-запрос)."""
        self.cursor.execute('SELECT 1 FROM Coins WHERE cat_num = ?', (kn,))
        return self.cursor.fetchone() is not None

    def _get_kn(self):
        """Возвращает словарь {год: [cat_num, ...]} из локальной БД."""
        self.cursor.execute('SELECT cat_num, begindate FROM Coins')
        res = {}
        for cat_num, begindate in self.cursor.fetchall():
            res.setdefault(_year_from(begindate), []).append(cat_num)
        return res

    def _download_one(self, year, kn):
        """Скачивает аверс и реверс одной монеты. Возвращает ошибку или None."""
        urls = {
            f'{kn}.jpg': f'https://cbr.ru/legacy/PhotoStore/img/{kn}.jpg',
            f'{kn}r.jpg': f'https://cbr.ru/legacy/PhotoStore/img/{kn}r.jpg',
        }
        for filename, url in urls.items():
            path = os.path.join(IMG_DIR, str(year), filename)
            if os.path.exists(path):
                continue
            try:
                response = requests.get(url, timeout=TIMEOUT)
                if response.status_code != 200:
                    return f'{kn}: HTTP {response.status_code} ({filename})'
                with open(path, 'wb') as f:
                    f.write(response.content)
            except requests.RequestException as error:
                return f'{kn}: {error}'
        return None

    def _download_images(self, year, cat_numbers):
        """Параллельно скачивает картинки для списка монет.

        Returns:
            Список сообщений об ошибках (пустой, если всё скачалось).
        """
        to_download = [kn for kn in cat_numbers if not (
            os.path.exists(os.path.join(IMG_DIR, str(year), f'{kn}.jpg'))
            and os.path.exists(os.path.join(IMG_DIR, str(year), f'{kn}r.jpg'))
        )]
        if not to_download:
            return []

        os.makedirs(os.path.join(IMG_DIR, str(year)), exist_ok=True)
        errors = []
        done = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {
                pool.submit(self._download_one, year, kn): kn
                for kn in to_download
            }
            for future in as_completed(futures):
                error = future.result()
                done += 1
                if error:
                    errors.append(error)
                _progress(f'Скачивание изображений {year}', done, len(to_download))
        return errors


def start(year_begin, db_path=DB_DEFAULT):
    """Создаёт базу и заполняет её с года year_begin по текущий.

    Каталожные номера идут с 1992 года. Повторные запуски не создают
    дубликатов (уникальный индекс на cat_num); после первого заполнения
    обновляйте базу через CoinDb(db_path).check_kn().
    """
    with sqlite3.connect(db_path) as connection:
        connection.execute(f'''
            CREATE TABLE IF NOT EXISTS Coins (
            id INTEGER PRIMARY KEY,
            {", ".join(f"{col} TEXT" for col in COLUMNS)},
            UNIQUE (cat_num)
            )
        ''')
        connection.execute(
            'CREATE UNIQUE INDEX IF NOT EXISTS idx_cat_num ON Coins(cat_num)'
        )

    print(f'База данных {db_path} готова, заполняем...')
    with CoinDb(db_path) as db:
        current_year = datetime.now().year
        for year in range(year_begin, current_year + 1):
            print(f'\n{year} год')
            added, failed = db.check_kn(year)
            if failed:
                for msg in failed:
                    print(f'Не удалось скачать: {msg}')
            print(f'Добавлено монет: {len(added)}')
    print('Готово')


# Обратная совместимость со старым именем
Coin_db = CoinDb
