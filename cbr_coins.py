"""
Модуль для получения данных по памятным и инвестиционным монетам
с SOAP-сервиса CoinsBaseWS сайта cbr.ru.
Основные функции:
    get_monet_detail_info(kn, lang)  — детали монеты по каталожному номеру;
    get_enum(name, lang) / req(data) — справочники серий, номиналов, металлов;
    search_coin(year, nominal, ...)  — поиск монет с фильтрами.
"""
import logging
from xml.sax.saxutils import escape
import requests
from requests.adapters import HTTPAdapter, Retry
from bs4 import BeautifulSoup

__all__ = [
    'CoinsWSError', 'get_monet_detail_info', 'get_enum', 'search_coin',
    'SERIES', 'NOMINALS', 'METALS', 'req',
]

log = logging.getLogger(__name__)

WS_URL = 'http://www.cbr.ru/CoinsBaseWS/CoinsBaseWS.asmx'
NS = 'http://web.cbr.ru/'
TIMEOUT = 15          # секунд на один HTTP-запрос
RETRIES = 3           # повторов при сетевых ошибках и 5xx

# Описание справочников: имя метода SOAP, тег элемента в ответе,
# теги русского и английского названий и тег идентификатора.
SERIES =   {'name': 'EnumSeries',   'tag': 'SE', 'tag_r': 'Name',       'tag_e': 'EName',      'id': 'Id'}
NOMINALS = {'name': 'EnumNominals', 'tag': 'EN', 'tag_r': 'Nominal_Rus','tag_e': 'Nominal_Eng','id': 'NominalID'}
METALS =   {'name': 'EnumMetals',   'tag': 'EM', 'tag_r': 'Metall_Rus', 'tag_e': 'Metall_Eng', 'id': 'MetallID'}


class CoinsWSError(RuntimeError):
    """Ошибка SOAP-сервиса ЦБ: HTTP-статус, Fault или неожиданный ответ."""


def _make_session() -> requests.Session:
    """Сессия с повторами на сетевые сбои и ошибки сервера."""
    session = requests.Session()
    retry = Retry(
        total=RETRIES,
        backoff_factor=0.5,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=('POST',),
    )
    session.mount('http://', HTTPAdapter(max_retries=retry))
    session.mount('https://', HTTPAdapter(max_retries=retry))
    return session


_session = _make_session()


def _soap_request(soap_action: str, body: str) -> BeautifulSoup:
    """Отправляет SOAP 1.1-запрос и возвращает распарсенный ответ.

    Args:
        soap_action: имя метода сервиса, например 'SearchMonet'.
        body: готовая XML-разметка внутренности soap:Body.

    Raises:
        CoinsWSError: сетевая ошибка, HTTP-ошибка или SOAP Fault.
    """
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body>'
        f'{body}'
        '</soap:Body>'
        '</soap:Envelope>'
    )
    headers = {
        'Content-Type': 'text/xml; charset=utf-8',
        'SOAPAction': f'{NS}{soap_action}',
    }
    try:
        response = _session.post(
            WS_URL, data=xml.encode('utf-8'), headers=headers, timeout=TIMEOUT,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        raise CoinsWSError(f'Сбой запроса к сервису ЦБ: {error}') from error

    soup = BeautifulSoup(response.content, 'xml')

    fault = soup.find('faultstring')
    if fault:
        raise CoinsWSError(f'Сервис ЦБ вернул ошибку: {fault.text.strip()}')
    return soup


def _first_text(tag, name: str):
    """Текст первого дочернего элемента name или None, если элемента нет."""
    nodes = tag.find_all(name)
    return nodes[0].get_text(strip=True) if nodes else None


def get_monet_detail_info(kn: str, lang: bool = False) -> dict:
    """Детальная информация по монете по каталожному номеру.

    Args:
        kn: каталожный номер монеты, например '5111-0012'.
        lang: False — русские поля, True — английские.

    Returns:
        Словарь {имя_поля_в_нижнем_регистре: строка или None}.
        Пустой словарь, если монета не найдена или ответ нестандартный.
    """
    eng = str(bool(lang)).lower()
    body = (
        f'<GetMonetDetailInfo xmlns="{NS}">'
        f'<CatNumber>{escape(str(kn))}</CatNumber>'
        f'<Eng>{eng}</Eng>'
        '</GetMonetDetailInfo>'
    )
    soup = _soap_request('GetMonetDetailInfo', body)

    result = soup.find('GetMonetDetailInfoResult')
    if result is None:
        return {}

    # Имена полей берём из схемы ответа; если схемы нет —
    # из имён дочерних тегов узла результата.
    fields = [
        el.get('name') for el in soup.find_all('xs:element') if el.get('name')
    ]
    if not fields:
        fields = sorted({
            tag.name for tag in result.find_all()
            if tag.name and tag.name[0].isupper()
        })

    res = {}
    for field in fields:
        node = result.find(field)
        res[field.lower()] = node.get_text(strip=True) if node else None
    return res


def get_enum(enum_def: dict, lang: bool = False) -> dict:
    """Справочник сервиса: серии, номиналы или металлы.

    Args:
        enum_def: одна из констант SERIES, NOMINALS, METALS.
        lang: False — названия по-русски, True — по-английски.

    Returns:
        Словарь {id: название}.
    """
    body = f'<{enum_def["name"]} xmlns="{NS}" />'
    soup = _soap_request(enum_def['name'], body)

    tag_name = enum_def['tag_e'] if lang else enum_def['tag_r']
    result = {}
    for tag in soup.find_all(enum_def['tag']):
        key = _first_text(tag, enum_def['id'])
        value = _first_text(tag, tag_name)
        if key is not None:
            result[key] = value
    return result


def req(enum_def: dict, l_eng: bool = False) -> dict:
    """Алиас get_enum с прежней сигнатурой."""
    return get_enum(enum_def, lang=l_eng)


def search_coin(year: str = '0', nominal: str = '-1', metal_id: str = '0',
                serie_id: str = '0', searchphrase: str = '',
                is_investment: str = '0') -> list:
    """Поиск монет с фильтрацией.

    Args:
        searchphrase: подстрока для поиска по названию или каталожному
            номеру, может быть пустой.
        year: год; если нужны все года — '0'.
        nominal: код номинала из справочника; если не используется — '-1'.
        metal_id: код металла из справочника; если не используется — '0'.
        serie_id: код серии из справочника; если не используется — '0'.
        is_investment: признак инвестиционной монеты — '1' или '0'.

    Returns:
        Список словарей с ключами CatNumber, DT, cname, nominal, metal, sname.
    """
    body = (
        f'<SearchMonet xmlns="{NS}">'
        f'<SearchPhrase>{escape(str(searchphrase))}</SearchPhrase>'
        f'<year>{escape(str(year))}</year>'
        f'<nominal>{escape(str(nominal))}</nominal>'
        f'<metal_id>{escape(str(metal_id))}</metal_id>'
        f'<serie_id>{escape(str(serie_id))}</serie_id>'
        f'<is_investment>{escape(str(is_investment))}</is_investment>'
        '</SearchMonet>'
    )
    soup = _soap_request('SearchMonet', body)

    res = []
    for tag in soup.find_all('CL'):
        dt = _first_text(tag, 'DT') or ''
        res.append({
            'CatNumber': _first_text(tag, 'CatNumber'),
            'DT': dt[:10],
            'cname': _first_text(tag, 'cname'),
            'nominal': _first_text(tag, 'nominal'),
            'metal': _first_text(tag, 'metal'),
            'sname': _first_text(tag, 'sname') or '',
        })
    return res
