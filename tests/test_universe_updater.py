from rans.universe.updater import (
    parse_nasdaq_symbols_from_text,
    parse_nasdaq100_symbols_from_html,
    parse_sp500_symbols_from_csv_text,
    parse_sp500_symbols_from_html,
)


def test_parse_sp500_html():
    html = """
    <html><body>
      <table id=\"constituents\">
        <tr><th>Symbol</th><th>Name</th></tr>
        <tr><td>MSFT</td><td>Microsoft</td></tr>
        <tr><td>BRK.B</td><td>Berkshire</td></tr>
      </table>
    </body></html>
    """
    symbols = parse_sp500_symbols_from_html(html)
    assert symbols == ["BRK B", "MSFT"]


def test_parse_nasdaq_text():
    text = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
AAPL|Apple Inc.|Q|N|N|100|N|N
MSFT|Microsoft Corporation|Q|N|N|100|N|N
File Creation Time: 20260305|\n"""
    symbols = parse_nasdaq_symbols_from_text(text)
    assert symbols == ["AAPL", "MSFT"]


def test_parse_nasdaq_filters_non_common_symbols():
    text = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
ABLVW|Abacus Warrant|Q|N|N|100|N|N
ZZZZY|Test Issue|Q|Y|N|100|N|N
TSLA|Tesla, Inc.|Q|N|N|100|N|N
"""
    symbols = parse_nasdaq_symbols_from_text(text)
    assert symbols == ["TSLA"]


def test_parse_sp500_csv_text():
    text = """Symbol,Security\nAAPL,Apple Inc.\nBRK.B,Berkshire Hathaway\n"""
    symbols = parse_sp500_symbols_from_csv_text(text)
    assert symbols == ["AAPL", "BRK B"]


def test_parse_nasdaq100_html():
    html = """
    <html><body>
      <table>
        <tr><th>Company</th><th>Ticker</th></tr>
        <tr><td>Apple</td><td>AAPL</td></tr>
        <tr><td>Microsoft</td><td>MSFT</td></tr>
      </table>
    </body></html>
    """
    symbols = parse_nasdaq100_symbols_from_html(html)
    assert symbols == ["AAPL", "MSFT"]
