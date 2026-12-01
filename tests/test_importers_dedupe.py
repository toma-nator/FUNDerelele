"""Regression tests for TD activity-CSV import correctness.

Covers re-importing overlapping exports (one with a blank Price, a later one with
Price filled in), cancelled-and-rebooked trades, identical same-day fills, USD
sell CAD amounts, same-ticker EXCH swaps, the "22 Apr 2026" date style, and the
FX-reconcile sanity guard. All names, amounts and refs are made up.

Runs under pytest *or* standalone: `python tests/test_importers_dedupe.py`.
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask
from models import db, Transaction, TickerMap
import importers

ACCT = 'TD Direct Investing - DEMO'
HEADER = (f'As of Date,2030-03-04 10:00,,,,,,\nAccount,{ACCT},,,,,,\n,,,,,,,\n'
          'Trade Date,Settle Date,Description,Action,Quantity,Price,Commission,Net Amount\n')

# Early export: Price blank, GLOBEX sell at a rate the broker later cancels.
EARLY = HEADER + (
    '04-Mar-30,05-Mar-30,ACME WIDGETS INC,BUY,20,,-9.99,-1009.99\n'
    '04-Mar-30,05-Mar-30,GLOBEX CORP,SELL,-5,,-9.99,690.01\n'
)
# Later export: same trades with Price filled in, the GLOBEX sell cancelled and
# re-booked at a corrected rate, plus a genuinely new dividend.
LATER = HEADER + (
    '05-Mar-30,05-Mar-30,INITECH LTD,DIV,10,,,4.50\n'
    '04-Mar-30,05-Mar-30,ACME WIDGETS INC AB-100001,BUY,20,50.00,-9.99,-1009.99\n'
    '04-Mar-30,05-Mar-30,GLOBEX CORP CONV TO CAD @38.00 %US PR CD-100002,SELL,-5,100.00,-9.99,690.01\n'
    '04-Mar-30,05-Mar-30,"GLOBEX CORP CANCELLATION OF MAR 04,30 CONV TO CAD @38.00 %US PR CD-100002",CXL,5,,9.99,-690.01\n'
    '04-Mar-30,05-Mar-30,GLOBEX CORP CONV TO CAD @40.00 %US PR CD-100002,SELL,-5,100.00,-9.99,700.01\n'
)

# Two genuinely identical fills on one day must both land.
TWIN = HEADER + (
    '06-Mar-30,07-Mar-30,ACME WIDGETS INC,BUY,10,50.00,-9.99,-509.99\n'
    '06-Mar-30,07-Mar-30,ACME WIDGETS INC,BUY,10,50.00,-9.99,-509.99\n'
)


def _app():
    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    return app


def _run(body):
    app = _app()
    with app.app_context():
        db.create_all()
        try:
            body()
        finally:
            db.session.remove()
            db.drop_all()


def _imp(content):
    return importers._run_import(lambda: importers._parse_content(content))


def _trades(ticker, ttype, d=date(2030, 3, 4)):
    return Transaction.query.filter_by(account=ACCT, ticker=ticker, type=ttype, date=d).all()


def test_overlapping_export_with_prices_is_not_reimported():
    def body():
        _imp(EARLY)
        r = _imp(LATER)
        assert len(_trades('ACME WIDGETS INC', 'Buy')) == 1   # price differs, still one trade
        assert r['imported'] == 2                              # new dividend + rebooked sell
    _run(body)


def test_cancelled_trade_is_replaced_by_rebooked_one():
    def body():
        _imp(EARLY)
        r = _imp(LATER)
        sells = _trades('GLOBEX CORP', 'Sell')
        assert r['cancelled'] == 1
        assert [round(t.net_cad, 2) for t in sells] == [700.01]
    _run(body)


def test_reimport_is_idempotent_in_any_order():
    def body():
        _imp(EARLY)
        _imp(LATER)
        assert _imp(LATER)['imported'] == 0
        assert _imp(EARLY)['imported'] == 0                    # stale export can't revive the cancelled sell
        assert len(_trades('GLOBEX CORP', 'Sell')) == 1
        assert len(_trades('ACME WIDGETS INC', 'Buy')) == 1
    _run(body)


def test_fresh_import_of_cancel_and_rebook_keeps_only_rebook():
    def body():
        r = _imp(LATER)
        sells = _trades('GLOBEX CORP', 'Sell')
        assert [round(t.net_cad, 2) for t in sells] == [700.01]
        assert r['cancelled'] == 0                             # nothing stored to remove
    _run(body)


def test_identical_fills_in_one_file_both_import():
    def body():
        assert _imp(TWIN)['imported'] == 2
        assert _imp(TWIN)['imported'] == 0
    _run(body)


def test_usd_sell_stores_cad_gross_not_usd():
    def body():
        _imp(LATER)
        (sell,) = _trades('GLOBEX CORP', 'Sell')
        assert sell.currency == 'USD'
        assert round(sell.amount_native, 2) == 500.00          # 5 × 100 USD
        assert round(sell.amount_cad, 2) == 710.00             # CAD net 700.01 + 9.99 fee
        # booked rate read back by the per-currency cash pools
        assert 1.3 < sell.amount_cad / sell.amount_native < 1.5
    _run(body)


def test_same_ticker_exch_swap_does_not_remove_shares_twice():
    def body():
        db.session.add_all([TickerMap(description='ZETA BIO IN*', ticker='ZETA'),
                            TickerMap(description='ZETA BIO TMP', ticker='ZETA'),
                            TickerMap(description='ZETA BIO INC', ticker='ZETA')])
        db.session.commit()
        csv = HEADER + (
            '20-Mar-30,20-Mar-30,ZETA BIO TMP,DISP,-27,,,9.04\n'
            '12-Mar-30,12-Mar-30,ZETA BIO TMP,EXCH,27,,,-899.88\n'
            '12-Mar-30,12-Mar-30,ZETA BIO IN*,EXCH,-27,,,899.88\n'
            '01-Mar-30,02-Mar-30,ZETA BIO INC,BUY,27,33.00,-9.99,-900.99\n'
        )
        _imp(csv)
        sells = Transaction.query.filter_by(ticker='ZETA', type='Sell').all()
        assert len(sells) == 1 and round(sells[0].net_cad, 2) == 9.04   # only the DISP
    _run(body)


def test_spelled_month_dates_parse():
    def body():
        csv = HEADER + '22 Apr 2030,23 Apr 2030,ACME WIDGETS INC,BUY,3,50.00,9.99,-159.99\n'
        assert _imp(csv)['imported'] == 1
        assert Transaction.query.filter_by(date=date(2030, 4, 22)).count() == 1
    _run(body)


def test_txpddv_distribution_imports_as_dividend():
    def body():
        csv = HEADER + '05-Apr-30,05-Apr-30,ACME BOND ETF,TXPDDV,85,,,5.66\n'
        assert _imp(csv)['imported'] == 1
        (d,) = Transaction.query.filter_by(type='Dividend').all()
        assert round(d.net_cad, 2) == 5.66
    _run(body)


def test_us_dividend_paid_in_cad_lands_in_cad_cash():
    def body():
        import calculations as calc
        csv = HEADER + (
            '30-Apr-30,30-Apr-30,GLOBEX CORP,DIV,10,,,14.00\n'
            '30-Apr-30,30-Apr-30,GLOBEX CORP CONVERT TO CAD @  1.40000,WHTX02,10,,,-2.10\n'
        )
        _imp(csv)
        pools = calc.get_cash_by_account_currency()[ACCT]
        assert pools == {'CAD': 11.90}                 # no phantom USD pool
    _run(body)


def test_symbol_column_defers_to_user_ticker_map():
    def body():
        db.session.add(TickerMap(description='ACME WIDGETS INC', ticker='ACME.NE'))
        db.session.commit()
        hdr = (f'As of Date,2030-04-06 10:00\nAccount,{ACCT}\n\n'
               'Trade Date,Settle Date,Description,Symbol,Action,Quantity,Price,Commission,Net Amount,Security Type,Currency\n')
        csv = hdr + (
            '06 Apr 2030,07 Apr 2030,ACME WIDGETS INC CDR C$HDG AB-100009,ACME,BUY,10,50.00,-9.99,-509.99,STOCK,CAD,\n'
            '06 Apr 2030,07 Apr 2030,GLOBEX CORP CD-100010,GBX,BUY,5,20.00,-9.99,-109.99,STOCK,CAD,\n'
        )
        _imp(csv)
        tickers = {t.ticker for t in Transaction.query.filter_by(type='Buy').all()}
        assert tickers == {'ACME.NE', 'GBX'}   # mapped description wins; else Symbol
    _run(body)


def test_fx_reconcile_refuses_inconsistent_rates():
    from currency import reconcile_account_fx

    def row(**kw):
        base = dict(date=date(2030, 1, 2), account='FX', ticker='GLOBEX CORP',
                    currency='USD', fees_cad=9.99, qty=10, price=100)
        base.update(kw)
        return Transaction(**base)

    def body():
        # A sane USD buy reconciles fine (implied rate ≈ market).
        db.session.add(row(type='Buy', amount_native=1000, amount_cad=1400, net_cad=-1409.99))
        db.session.commit()
        assert reconcile_account_fx('FX') == 1
        # A sell whose CAD amount was stored in USD skews the pool → refused.
        db.session.add(row(type='Sell', amount_native=1000, amount_cad=1000, net_cad=1390.01))
        db.session.commit()
        try:
            reconcile_account_fx('FX')
        except ValueError:
            return
        raise AssertionError('expected the reconcile to be refused')
    _run(body)


# ── standalone runner ────────────────────────────────────────────────────────
if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    passed = 0
    for t in tests:
        try:
            t()
            passed += 1
            print(f'  PASS  {t.__name__}')
        except Exception as e:
            print(f'  FAIL  {t.__name__}: {e!r}')
    print(f'\n{passed}/{len(tests)} passed')
    sys.exit(0 if passed == len(tests) else 1)
