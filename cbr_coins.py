"""Получение данных по памятным и инвестиционным монетам
с SOAP-сервиса CoinsBaseWS сайта cbr.ru.
"""
from functools import lru_cache
from lxml import etree
from requests import Session
from requests.adapters import HTTPAdapter, Retry
from zeep import Client
from zeep.exceptions import Error as ZeepError
from zeep.transports import Transport


__all__ = [
    'CoinsWSError', 'get_monet_detail_info', 'get_enum', 'search_coin',
    'SERIES', 'NOMINALS', 'METALS',
]

WSDL_URL = 'http://www.cbr.ru/CoinsBaseWS/CoinsBaseWS.asmx?WSDL'

# (имя метода, тег записи, тег id, тег русского названия, тег английского)
SERIES =   ('EnumSeries',   'SE', 'Id',        'Name',        'EName')
NOMINALS = ('EnumNominals', 'EN', 'NominalID', 'Nominal_Rus', 'Nominal_Eng')
METALS =   ('EnumMetals',   'EM', 'MetallID',  'Metall_Rus',  'Metall_Eng')

class CoinsWSError(RuntimeError):
    """Ошибка SOAP-сервиса ЦБ."""

_session = Session()
_retry = Retry(total=3, backoff_factor=0.5,
               status_forcelist=(500, 502, 503, 504), allowed_methods=('POST',))
_adapter = HTTPAdapter(max_retries=_retry)
_session.mount('http://', _adapter)
_session.mount('https://', _adapter)
_client = Client(WSDL_URL, transport=Transport(session=_session, timeout=15))

def _local(element) -> str:
    return etree.QName(element).localname

def _call(method: str, **params) -> bytes:
    """Вызывает метод сервиса и возвращает сырое тело ответа."""
    try:
        with _client.settings(raw_response=True):
            response = getattr(_client.service, method)(**params)
        response.raise_for_status()
        return response.content
    except (ZeepError, Exception) as error:
        raise CoinsWSError(f'Сбой запроса к сервису ЦБ ({method}): {error}') from error

def _rows(root) -> list:
    """Строки данных из diffgram'а ответа (сервис отдаёт DataSet)."""
    rows = []
    for element in root.iter():
        if _local(element) != 'diffgram':
            continue
        for container in element:
            if _local(container) != 'schema':
                rows.extend(r for r in container if isinstance(r.tag, str))
        break
    return rows

def _field(record, tag: str):
    """Текст дочернего элемента tag или None (пустой или xsi:nil)."""
    node = record.find(tag)
    if node is None or node.get('{http://www.w3.org/2001/XMLSchema-instance}nil') == 'true':
        return None
    return (node.text or '').strip() or None

def get_monet_detail_info(kn: str, lang: bool = False) -> dict:
    """Детали монеты по каталожному номеру, например '5111-0012'."""
    root = etree.fromstring(_call('GetMonetDetailInfo', CatNumber=str(kn), Eng=bool(lang)))
    for record in _rows(root):
        return {
            _local(field).lower(): (field.text or '').strip() or None
            for field in record if isinstance(field.tag, str)
        }
    return {}

@lru_cache(maxsize=None)
def get_enum(enum_def: tuple, lang: bool = False) -> dict:
    """Справочник (SERIES, NOMINALS или METALS): {id: название}."""
    name_tag = enum_def[4] if lang else enum_def[3]
    method, row_tag, id_tag = enum_def[0], enum_def[1], enum_def[2]
    root = etree.fromstring(_call(method))
    result = {}
    for row in _rows(root):
        if _local(row) == row_tag:
            key = _field(row, id_tag)
            if key is not None:
                result[key] = _field(row, name_tag)
    return result

def search_coin(year: str = '0', nominal: str = '-1', metal_id: str = '0',
                serie_id: str = '0', searchphrase: str = '',
                is_investment: str = '0') -> list:
    """Поиск монет с фильтрами. Возвращает список словарей с ключами
    CatNumber, DT, cname, nominal, metal, sname."""
    root = etree.fromstring(_call(
        'SearchMonet',
        SearchPhrase=str(searchphrase), year=str(year), nominal=str(nominal),
        metal_id=str(metal_id), serie_id=str(serie_id),
        is_investment=str(is_investment),
    ))
    coins = []
    for row in _rows(root):
        if _local(row) != 'CL':
            continue
        dt = _field(row, 'DT') or ''
        coins.append({
            'CatNumber': _field(row, 'CatNumber'),
            'DT': dt[:10],
            'cname': _field(row, 'cname'),
            'nominal': _field(row, 'nominal'),
            'metal': _field(row, 'metal'),
            'sname': _field(row, 'sname') or '',
        })
    return coins
