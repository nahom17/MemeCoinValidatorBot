"""Offline-only safety tests: no real API, RPC, wallet funds or services."""
import base64
import time
from dataclasses import replace

import pytest
import requests
from solders.address_lookup_table_account import AddressLookupTableAccount
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.null_signer import NullSigner
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

from bot import buyer, seller, trader
from bot.config import Settings


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected real network request")
    monkeypatch.setattr(requests, "post", forbidden)
    monkeypatch.setattr(requests, "get", forbidden)
    cfg = Settings()
    for module in (trader, buyer, seller):
        monkeypatch.setattr(module, "get_settings", lambda: cfg)


def settings(monkeypatch, **changes):
    cfg = replace(Settings(), **changes)
    for module in (trader, buyer, seller):
        monkeypatch.setattr(module, "get_settings", lambda: cfg)
    return cfg


@pytest.fixture
def live(monkeypatch):
    key = Keypair()
    program = Pubkey.from_string(trader.TOKEN_PROGRAM)
    cfg = settings(monkeypatch, mode="live", enable_live_trading=True,
                   private_key=str(key), allowed_program_ids=(str(program), trader.SYSTEM_PROGRAM),
                   confirmation_timeout=0.01, confirmation_poll_interval=0.001)
    return cfg, key, program


def ata(wallet, mint):
    return Pubkey.find_program_address(
        [bytes(wallet), bytes(Pubkey.from_string(trader.TOKEN_PROGRAM)), bytes(mint)],
        Pubkey.from_string(trader.ASSOCIATED_TOKEN_PROGRAM),
    )[0]


def counterparty(mint):
    return Pubkey.find_program_address([bytes(mint)], Pubkey.from_string(trader.SYSTEM_PROGRAM))[0]


def transaction(wallet, mint, program, *, signers=(), payer=None, data=b"\x01", tables=(), side="buy"):
    target = ata(wallet, mint)
    accounts = [AccountMeta(wallet, True, True), AccountMeta(mint, False, False),
                AccountMeta(target, False, True)]
    accounts += [AccountMeta(signer, True, False) for signer in signers]
    instructions = [Instruction(program, data, accounts)]
    if str(program) == trader.TOKEN_PROGRAM and data == b"\x01":
        foreign = counterparty(mint)
        other = ata(foreign, mint)
        source, destination, authority = ((other, target, foreign) if side == "buy"
                                           else (target, other, wallet))
        token_accounts = [AccountMeta(source, False, True), AccountMeta(mint, False, False),
                          AccountMeta(destination, False, True), AccountMeta(authority, authority == wallet, False)]
        token_accounts += [AccountMeta(signer, True, False) for signer in signers]
        sol_source, sol_destination = (wallet, foreign) if side == "buy" else (foreign, wallet)
        # Mock RPC snapshots exercise validation only. A foreign nonsigner would
        # fail real Solana authority checks; these are not funded route fixtures.
        instructions = [Instruction(program, b"\x0c" + (10_000_000).to_bytes(8, "little") + b"\x06", token_accounts),
                        Instruction(Pubkey.from_string(trader.SYSTEM_PROGRAM),
                                    (2).to_bytes(4, "little") + (10_000_000 if side == "buy" else 9_900_000).to_bytes(8, "little"),
                                    [AccountMeta(sol_source, sol_source == wallet, True),
                                     AccountMeta(sol_destination, False, True)])]
    message = MessageV0.try_compile(payer or wallet, instructions,
                                    list(tables), Hash.new_unique())
    required = message.account_keys[:message.header.num_required_signatures]
    return VersionedTransaction(message, [NullSigner(pubkey) for pubkey in required])


def account(owner, raw=b"", lamports=1):
    return {"owner": owner, "executable": False, "lamports": lamports,
            "data": [base64.b64encode(raw).decode(), "base64"]}


def wallet_account(lamports=1_000_000_000):
    return account(trader.SYSTEM_PROGRAM, lamports=lamports)


def token_account(wallet, mint, quantity):
    raw = bytearray(165)
    raw[:32], raw[32:64] = bytes(mint), bytes(wallet)
    raw[64:72] = int(quantity).to_bytes(8, "little")
    raw[108] = 1
    return account(trader.TOKEN_PROGRAM, raw)


def mint_account():
    raw = bytearray(82)
    raw[44], raw[45] = 6, 1
    return account(trader.TOKEN_PROGRAM, raw)


def token_entry(wallet, mint, raw_amount, index=1):
    return {"accountIndex": index, "mint": str(mint), "owner": str(wallet),
            "programId": trader.TOKEN_PROGRAM,
            "uiTokenAmount": {"amount": str(raw_amount), "decimals": 6, "uiAmount": None}}


def executed(signature, wallet, mint, *, side="buy", quantity=10_000_000,
             old_sol=1_000_000_000, new_sol=None):
    if new_sol is None:
        new_sol = old_sol - 10_055_000 if side == "buy" else old_sol + 9_845_000
    pre = [] if side == "buy" else [token_entry(wallet, mint, quantity)]
    post = [token_entry(wallet, mint, quantity)] if side == "buy" else [token_entry(wallet, mint, 0)]
    return {"meta": {"err": None, "fee": 55_000, "preBalances": [old_sol, 0, 1],
                     "postBalances": [new_sol, 1, 1], "preTokenBalances": pre, "postTokenBalances": post},
            "transaction": {"signatures": [signature],
                            "message": {"accountKeys": [{"pubkey": str(wallet), "signer": True},
                                                        str(ata(wallet, mint)), str(mint)]}}}


class Response:
    def __init__(self, *, content=b"tx", body=None, error=None):
        self.content, self.body, self.error = content, body, error

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        return self.body


def test_payload_preserves_point_zero_one_sol(monkeypatch, live):
    cfg, key, _ = live
    mint = str(Pubkey.new_unique())
    calls = []
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: calls.append((args, kwargs)) or Response())
    assert trader.get_pumpportal_transaction(str(key.pubkey()), "buy", mint, .01) == b"tx"
    payload = calls[0][1]["data"]
    assert payload["amount"] == .01
    assert payload["denominatedInSol"] == "true"
    assert payload["priorityFee"] == cfg.priority_fee_sol
    assert calls[0][1]["timeout"] <= 30


def test_percentage_payload_is_not_cast_to_integer(monkeypatch, live):
    _, key, _ = live
    calls = []
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: calls.append(kwargs["data"]) or Response())
    trader.get_pumpportal_transaction(str(key.pubkey()), "sell", str(Pubkey.new_unique()), "100%", False)
    assert calls[0]["amount"] == "100%"
    assert calls[0]["denominatedInSol"] == "false"


@pytest.mark.parametrize("action,amount,denomination", [
    ("swap", .01, True), ("buy", .021, True), ("buy", float("nan"), True),
    ("buy", True, True), ("sell", "101%", False), ("sell", "bad", False),
    ("sell", "-1%", False), ("sell", "nan%", False), ("sell", 0, False),
    ("sell", .01, True), ("buy", 1, False),
])
def test_invalid_provider_intent_has_no_network(live, action, amount, denomination):
    _, key, _ = live
    with pytest.raises(trader.TradeError):
        trader.get_pumpportal_transaction(str(key.pubkey()), action, str(Pubkey.new_unique()), amount, denomination)


def test_live_disabled_never_requests_or_signs(monkeypatch):
    settings(monkeypatch, mode="live", enable_live_trading=False)
    for call in (
        lambda: trader.trade_local(token_mint=str(Pubkey.new_unique()), amount_sol=.01),
        lambda: trader.get_pumpportal_transaction(str(Pubkey.new_unique()), "buy", str(Pubkey.new_unique()), .01),
        lambda: trader.sign_and_send_transaction(b"anything", "", "https://rpc.invalid", expected={}),
        lambda: trader.reconcile_trade("x", str(Pubkey.new_unique()), "buy"),
    ):
        with pytest.raises(trader.TradeError) as caught:
            call()
        assert caught.value.definitively_failed


def test_empty_allowlist_blocks_live(monkeypatch):
    key = Keypair()
    settings(monkeypatch, mode="live", enable_live_trading=True, private_key=str(key))
    with pytest.raises(trader.TradeError):
        trader.trade_local(token_mint=str(Pubkey.new_unique()), on_submit=lambda _: None)


def paper_token(**changes):
    token = {"mint": str(Pubkey.new_unique()), "price_sol": .001,
             "price_observed_at": time.time(), "quantity": 10.0}
    token.update(changes)
    return token


def test_paper_never_constructs_signs_or_sends(monkeypatch):
    monkeypatch.setattr(trader, "VersionedTransaction", lambda *a, **k: pytest.fail("paper signed"))
    monkeypatch.setattr(trader, "Keypair", lambda *a, **k: pytest.fail("paper needs key"))
    token = paper_token()
    result = trader.trade_local(token=token, amount_sol=.01)
    assert result and result.status == "confirmed" and result.mode == "paper"
    assert result.quantity == pytest.approx(.01 / (.001 * 1.01))
    assert result.sol_amount == pytest.approx(.010055)
    assert result.price == pytest.approx(result.sol_amount / result.quantity)
    sold = trader.trade_local(token=token, side="sell", amount="100%", denominated_in_sol=False)
    assert sold.quantity == 10
    assert sold.sol_amount == pytest.approx(.009845)
    assert sold.price == pytest.approx(.0009845)


@pytest.mark.parametrize("change", [
    {"price_sol": None}, {"price_sol": "0.001"}, {"price_sol": float("nan")},
    {"price_sol": 0}, {"price_sol": True}, {"price_observed_at": 1},
    {"price_observed_at": time.time() + 100}, {"price_observed_at": None},
])
def test_paper_rejects_missing_unsupported_stale_quotes(change):
    with pytest.raises(trader.TradeError):
        trader.trade_local(token=paper_token(**change))


def test_paper_sell_requires_real_quantity():
    with pytest.raises(trader.TradeError):
        trader.trade_local(token=paper_token(quantity=None), side="sell")
    with pytest.raises(trader.TradeError):
        trader.trade_local(token=paper_token(quantity=10), side="sell", amount=11)


def test_wrappers_forward_quote_callback_and_exact_sell_contract(monkeypatch):
    token = paper_token()
    callback = lambda signature: None
    calls = []
    result = trader.TradeResult("paper-x", "confirmed", "buy", token["mint"], "paper", 10, .01, .001)
    def fake(**kwargs):
        calls.append(kwargs)
        return result
    monkeypatch.setattr(buyer, "trade_local", fake)
    monkeypatch.setattr(seller, "trade_local", fake)
    assert buyer.buy_token(token, on_submit=callback) is result
    assert seller.sell_token(token, on_submit=callback) is result
    assert calls[0]["amount_sol"] == .01
    assert calls[0]["on_submit"] is callback
    assert calls[1]["amount"] == "100%"
    assert calls[1]["denominated_in_sol"] is False
    assert calls[1]["token"] is token
    assert calls[1]["on_submit"] is callback


@pytest.mark.parametrize("module,function", [(buyer, "buy_token"), (seller, "sell_token")])
def test_wrappers_preserve_pending(monkeypatch, module, function):
    pending = trader.TradePending("saved-signature")
    def fail(**kwargs):
        raise pending
    monkeypatch.setattr(module, "trade_local", fail)
    with pytest.raises(trader.TradePending) as caught:
        getattr(module, function)(paper_token())
    assert caught.value is pending
    assert caught.value.signature == "saved-signature"
    assert not caught.value.definitively_failed


def test_truth_only_confirmed():
    result = trader.TradeResult("s", "pending", "buy", "mint", "live", 0, 0, 0)
    assert not result
    assert replace(result, status="confirmed")


def intent(mint, side="buy", amount=.01):
    return trader.TradeIntent(side, str(mint), amount, side == "buy",
                              reference_price_sol=.001, price_observed_at=time.time(),
                              expected_position_quantity=10 if side == "sell" else None)


def submit(tx, cfg, key, expected):
    return trader.sign_and_send_transaction(bytes(tx), str(key), cfg.rpc_url,
                                            expected=expected, on_submit=lambda _: None)


def test_expected_intent_is_mandatory(live):
    cfg, key, program = live
    tx = transaction(key.pubkey(), Pubkey.new_unique(), program)
    with pytest.raises(trader.TradeError, match="intent"):
        submit(tx, cfg, key, None)


def test_invalid_mint_signer_payer_and_program_reject_before_network(live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    cases = [
        (transaction(key.pubkey(), mint, program), intent(Pubkey.new_unique()), "mint"),
        (transaction(key.pubkey(), mint, program, signers=(Pubkey.new_unique(),)), intent(mint), "signer"),
        (transaction(key.pubkey(), mint, program, payer=Pubkey.new_unique()), intent(mint), "signer"),
        (transaction(key.pubkey(), mint, Pubkey.new_unique()), intent(mint), "allowlist"),
    ]
    for tx, expected, message in cases:
        with pytest.raises(trader.TradeError, match=message):
            submit(tx, cfg, key, expected)


def test_address_tables_fail_closed(live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    table = AddressLookupTableAccount(Pubkey.new_unique(), [ata(key.pubkey(), mint)])
    tx = transaction(key.pubkey(), mint, program, tables=(table,))
    assert tx.message.address_table_lookups
    with pytest.raises(trader.TradeError, match="address-table"):
        submit(tx, cfg, key, intent(mint))


@pytest.mark.parametrize("tag", [4, 6, 9, 13])
def test_token_approval_authority_and_close_are_rejected(monkeypatch, live, tag):
    cfg, key, _ = live
    program = Pubkey.from_string(trader.TOKEN_PROGRAM)
    cfg = settings(monkeypatch, mode="live", enable_live_trading=True, private_key=str(key),
                   allowed_program_ids=(str(program),))
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program, data=bytes([tag]))
    with pytest.raises(trader.TradeError, match="suspicious token"):
        submit(tx, cfg, key, intent(mint))


@pytest.mark.parametrize("tag", [0, 1, 4, 5, 6, 7, 8])
def test_system_nonce_assign_and_other_unverified_ops_reject(monkeypatch, live, tag):
    _, key, _ = live
    program = Pubkey.from_string(trader.SYSTEM_PROGRAM)
    cfg = settings(monkeypatch, mode="live", enable_live_trading=True, private_key=str(key),
                   allowed_program_ids=(str(program),))
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program, data=tag.to_bytes(4, "little"))
    with pytest.raises(trader.TradeError, match="suspicious system"):
        submit(tx, cfg, key, intent(mint))


def install_live_rpc(monkeypatch, cfg, key, tx, mint, *, side="buy", send_error=None,
                     simulation_change=None, metadata=None, journal=None):
    signature = str(VersionedTransaction(tx.message, [key]).signatures[0])
    target = str(ata(key.pubkey(), mint))
    wallet = str(key.pubkey())
    initial = token_account(key.pubkey(), mint, 10_000_000 if side == "sell" else 0)
    before = {wallet: wallet_account(), target: initial, str(mint): mint_account()}
    foreign = counterparty(mint)
    before[str(foreign)] = wallet_account()
    before[str(ata(foreign, mint))] = token_account(foreign, mint, 50_000_000 if side == "buy" else 0)
    post_sol = 989_945_000 if side == "buy" else 1_009_845_000
    post_tokens = 10_000_000 if side == "buy" else 0
    after = [wallet_account(post_sol), token_account(key.pubkey(), mint, post_tokens)]
    calls = []
    def rpc(method, params, config):
        calls.append((method, params))
        if method == "getAccountInfo":
            return {"value": mint_account()}
        if method == "getTokenAccountsByOwner":
            if side == "sell" and params[1]["programId"] == trader.TOKEN_PROGRAM:
                return {"value": [{"pubkey": target, "account": {
                    "owner": trader.TOKEN_PROGRAM, "data": {"parsed": {"type": "account", "info": {
                        "owner": wallet, "mint": str(mint), "tokenAmount": {"amount": "10000000"}}}}}}]}
            return {"value": []}
        if method == "getMultipleAccounts":
            return {"value": [before.get(address) for address in params[0]]}
        if method == "simulateTransaction":
            monitored = params[1]["accounts"]["addresses"]
            assert len(monitored) <= len(tx.message.account_keys)
            assert set(monitored) <= {str(key) for key in tx.message.account_keys}
            value = {"err": None, "accounts": list(after), "innerInstructions": []}
            if simulation_change:
                simulation_change(value)
            return {"value": value}
        if method == "sendTransaction":
            if journal is not None:
                assert journal == [signature]
            if send_error:
                raise send_error
            return signature
        if method == "getSignatureStatuses":
            return {"value": [{"err": None, "confirmationStatus": "confirmed"}]}
        if method == "getTransaction":
            return metadata if metadata is not None else executed(signature, key.pubkey(), mint, side=side)
        raise AssertionError(method)
    monkeypatch.setattr(trader, "_rpc", rpc)
    return signature, calls


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_live_simulates_journals_identical_bytes_and_reconciles(monkeypatch, live, side):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program, side=side)
    journal = []
    signature, calls = install_live_rpc(monkeypatch, cfg, key, tx, mint, side=side, journal=journal)
    expected = intent(mint, side, .01 if side == "buy" else "100%")
    result = trader.sign_and_send_transaction(bytes(tx), str(key), cfg.rpc_url,
                                              expected=expected, on_submit=journal.append)
    assert result.signature == signature and result
    assert result.quantity == 10
    assert result.sol_amount == pytest.approx(.010055 if side == "buy" else .009845)
    assert result.price == pytest.approx(result.sol_amount / 10)
    simulate = next(params for method, params in calls if method == "simulateTransaction")
    send = next(params for method, params in calls if method == "sendTransaction")
    assert simulate[0] == send[0]
    assert simulate[1]["sigVerify"] is True
    assert send[1]["skipPreflight"] is False


def test_missing_journal_never_signs(live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    with pytest.raises(trader.TradeError, match="on_submit"):
        trader.sign_and_send_transaction(bytes(tx), str(key), cfg.rpc_url, expected=intent(mint))


def test_journal_failure_does_not_broadcast(monkeypatch, live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    _, calls = install_live_rpc(monkeypatch, cfg, key, tx, mint)
    def fail(signature):
        raise OSError("disk full")
    with pytest.raises(trader.TradeError, match="journal"):
        trader.sign_and_send_transaction(bytes(tx), str(key), cfg.rpc_url, expected=intent(mint), on_submit=fail)
    assert "sendTransaction" not in [method for method, _ in calls]


def test_ambiguous_send_is_pending_with_local_signature(monkeypatch, live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    signature, _ = install_live_rpc(monkeypatch, cfg, key, tx, mint,
                                    send_error=trader._RPCError("sendTransaction"))
    with pytest.raises(trader.TradePending) as caught:
        submit(tx, cfg, key, intent(mint))
    assert caught.value.signature == signature
    assert not caught.value.definitively_failed


def test_explicit_preflight_rejection_is_failed(monkeypatch, live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    signature, _ = install_live_rpc(monkeypatch, cfg, key, tx, mint,
                                    send_error=trader._RPCError("sendTransaction", -32002))
    with pytest.raises(trader.TradeError) as caught:
        submit(tx, cfg, key, intent(mint))
    assert caught.value.signature == signature and caught.value.definitively_failed


@pytest.mark.parametrize("mutation", ["sol_loss", "no_tokens", "bad_encoding", "authority", "err"])
def test_bad_simulation_rejects_before_broadcast(monkeypatch, live, mutation):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    def change(value):
        if mutation == "sol_loss":
            value["accounts"][0] = wallet_account(900_000_000)
        elif mutation == "no_tokens":
            value["accounts"][1] = token_account(key.pubkey(), mint, 0)
        elif mutation == "bad_encoding":
            value["accounts"][1] = account(trader.TOKEN_PROGRAM, b"bad")
        elif mutation == "authority":
            raw = bytearray(trader._account_data(value["accounts"][1]))
            raw[72] = 1
            value["accounts"][1] = account(trader.TOKEN_PROGRAM, raw)
        else:
            value["err"] = {"InstructionError": [0, "Custom"]}
    _, calls = install_live_rpc(monkeypatch, cfg, key, tx, mint, simulation_change=change)
    with pytest.raises(trader.TradeError):
        submit(tx, cfg, key, intent(mint))
    assert "sendTransaction" not in [method for method, _ in calls]


def test_sell_percentage_requires_full_target_balance_reduction(monkeypatch, live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program, side="sell")
    def change(value):
        value["accounts"][1] = token_account(key.pubkey(), mint, 1_000_000)
    _, calls = install_live_rpc(monkeypatch, cfg, key, tx, mint, side="sell", simulation_change=change)
    with pytest.raises(trader.TradeError, match="quantity"):
        submit(tx, cfg, key, intent(mint, "sell", "100%"))
    assert "sendTransaction" not in [method for method, _ in calls]


def test_unrelated_token_reduction_is_rejected(live):
    cfg, key, _ = live
    mint, other = Pubkey.new_unique(), Pubkey.new_unique()
    before = [wallet_account(), token_account(key.pubkey(), mint, 0), token_account(key.pubkey(), other, 100)]
    after = [wallet_account(989_945_000), token_account(key.pubkey(), mint, 10_000_000),
             token_account(key.pubkey(), other, 99)]
    with pytest.raises(trader.TradeError, match="unrelated"):
        trader._validate_simulation({"err": None, "accounts": after}, [], ["w", "t", "o"], before,
                                    key.pubkey(), intent(mint), cfg, 6)


@pytest.mark.parametrize("state", ["failed", "expired", "pending", "processed_expired", "metadata_missing"])
def test_confirmation_terminal_and_ambiguous_states(monkeypatch, live, state):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    def rpc(method, params, config):
        if method == "getSignatureStatuses":
            if state == "failed":
                status = {"err": {"InstructionError": [0, "Custom"]}, "confirmationStatus": "confirmed"}
            elif state in ("pending", "expired"):
                status = None
            else:
                status = {"err": None, "confirmationStatus": "processed" if state == "processed_expired" else "confirmed"}
            return {"value": [status]}
        if method == "isBlockhashValid":
            return {"value": state != "expired"}
        if method == "getTransaction":
            return None
        raise AssertionError(method)
    monkeypatch.setattr(trader, "_rpc", rpc)
    exception = trader.TradeError if state == "failed" else trader.TradePending
    with pytest.raises(exception) as caught:
        trader._confirm("signature", Hash.new_unique(), intent(mint), key.pubkey(), cfg)
    assert caught.value.signature == "signature"
    assert caught.value.definitively_failed == (state == "failed")


def test_reconcile_confirmed_unresolved_and_failed(monkeypatch, live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    signature, _ = install_live_rpc(monkeypatch, cfg, key, tx, mint)
    assert trader.reconcile_trade(signature, str(mint), "buy").quantity == 10
    def unresolved(method, params, cfg):
        return {"value": [None]} if method == "getSignatureStatuses" else None
    monkeypatch.setattr(trader, "_rpc", unresolved)
    assert trader.reconcile_trade(signature, str(mint), "buy") is None
    monkeypatch.setattr(trader, "_rpc", lambda *args: {"value": [{"err": "failed"}]})
    with pytest.raises(trader.TradeError) as caught:
        trader.reconcile_trade(signature, str(mint), "buy")
    assert caught.value.definitively_failed


def test_confirmed_malformed_execution_remains_pending(live):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    with pytest.raises(trader.TradePending):
        trader._parse_execution({"meta": {}}, "s", str(mint), "buy", key.pubkey(), cfg)
    tx = executed("s", key.pubkey(), mint)
    tx["meta"]["postTokenBalances"][0].pop("owner")
    with pytest.raises(trader.TradePending):
        trader._parse_execution(tx, "s", str(mint), "buy", key.pubkey(), cfg)


@pytest.mark.parametrize("body", [None, {}, {"result": None}, {"jsonrpc": "2.0", "id": 1, "error": {"code": -1}}])
def test_rpc_envelopes_are_checked(monkeypatch, body):
    cfg = Settings()
    monkeypatch.setattr(requests, "post", lambda *a, **k: Response(body=body))
    with pytest.raises(trader.TradeError):
        trader._rpc("example", [], cfg)


def test_rpc_http_and_timeout_errors_are_sanitized(monkeypatch):
    cfg = Settings()
    monkeypatch.setattr(requests, "post", lambda *a, **k: Response(error=requests.HTTPError("secret endpoint")))
    with pytest.raises(trader.TradeError) as caught:
        trader._rpc("example", [], cfg)
    assert "secret" not in str(caught.value)
    def timeout(*a, **k):
        raise requests.Timeout("secret endpoint")
    monkeypatch.setattr(requests, "post", timeout)
    with pytest.raises(trader.TradeError) as caught:
        trader._rpc("example", [], cfg)
    assert "secret" not in str(caught.value)


def test_proper_configurable_exits(monkeypatch):
    settings(monkeypatch, take_profit_pct=1.0, stop_loss_pct=.3, trailing_stop_pct=.2, max_hold_seconds=100)
    assert seller.should_sell({}, 1, 2) == "take_profit"
    assert seller.should_sell({}, 1, .69) == "stop_loss"
    assert seller.should_sell({}, 1, 1.1) is None
    assert seller.should_sell({}, 1, 1.1, peak_price=1.5) == "trailing_stop"
    assert seller.should_sell({}, 1, 1.1, buy_time=100, now=200) == "time_exit"
    assert seller.should_sell({}, 1, 1.1, buy_time=100, now=199) is None


@pytest.mark.parametrize("entry,current", [(0, 1), (1, 0), (-1, 1), (True, 1), (1, float("nan")), ("1", 1)])
def test_exits_validate_positive_prices(entry, current):
    with pytest.raises(ValueError):
        seller.should_sell({}, entry, current)


def test_exits_validate_peak_and_times():
    with pytest.raises(ValueError):
        seller.should_sell({}, 1, 1.1, peak_price=1)
    with pytest.raises(ValueError):
        seller.should_sell({}, 1, 1.1, buy_time=200, now=100)


def test_unexpected_postsubmission_error_is_pending(monkeypatch, live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    signature, _ = install_live_rpc(monkeypatch, cfg, key, tx, mint,
                                    send_error=RuntimeError("unexpected RPC client error"))
    with pytest.raises(trader.TradePending) as caught:
        submit(tx, cfg, key, intent(mint))
    assert caught.value.signature == signature
    assert not caught.value.definitively_failed


def test_unexpected_confirmation_crash_is_pending(monkeypatch, live):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    signature, _ = install_live_rpc(monkeypatch, cfg, key, tx, mint)
    def crash(*args):
        raise RuntimeError("unexpected confirmation crash")
    monkeypatch.setattr(trader, "_confirm", crash)
    with pytest.raises(trader.TradePending) as caught:
        submit(tx, cfg, key, intent(mint))
    assert caught.value.signature == signature


def test_partial_confirmed_percentage_sale_needs_reconciliation(live):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    tx = executed("s", key.pubkey(), mint, side="sell")
    tx["meta"]["postTokenBalances"][0]["uiTokenAmount"]["amount"] = "5000000"
    with pytest.raises(trader.TradePending):
        trader._parse_execution(tx, "s", str(mint), "sell", key.pubkey(), cfg,
                                intent(mint, "sell", "100%"))


@pytest.mark.parametrize("mutation", ["fee", "budget", "duplicate", "index", "program", "decimals", "payer"])
def test_confirmed_metadata_anomalies_are_not_safely_failed(live, mutation):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    tx = executed("s", key.pubkey(), mint)
    if mutation == "fee":
        tx["meta"]["fee"] = 2_000_000
    elif mutation == "budget":
        tx["meta"]["postBalances"][0] = 100_000_000
    elif mutation == "duplicate":
        tx["meta"]["postTokenBalances"].append(tx["meta"]["postTokenBalances"][0])
    elif mutation == "index":
        tx["meta"]["postTokenBalances"][0]["accountIndex"] = -1
    elif mutation == "program":
        tx["meta"]["postTokenBalances"][0]["programId"] = trader.TOKEN_2022_PROGRAM
    elif mutation == "decimals":
        tx["meta"]["postTokenBalances"][0]["uiTokenAmount"]["decimals"] = True
    else:
        tx["transaction"]["message"]["accountKeys"][0]["signer"] = False
    with pytest.raises(trader.TradePending):
        trader._parse_execution(tx, "s", str(mint), "buy", key.pubkey(), cfg)


def test_confirmed_chain_error_is_definitive(live):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    tx = executed("s", key.pubkey(), mint)
    tx["meta"]["err"] = {"InstructionError": [0, "Custom"]}
    with pytest.raises(trader.TradeError) as caught:
        trader._parse_execution(tx, "s", str(mint), "buy", key.pubkey(), cfg)
    assert caught.value.definitively_failed
    assert not isinstance(caught.value, trader.TradePending)


def test_inner_approval_cannot_hide_unchanged_balance(monkeypatch, live):
    import base58
    cfg, key, _ = live
    cfg = replace(cfg, allowed_program_ids=cfg.allowed_program_ids + (trader.TOKEN_PROGRAM,))
    mint = Pubkey.new_unique()
    keys = [str(key.pubkey()), trader.TOKEN_PROGRAM]
    before = [wallet_account(), None]
    after = [wallet_account(989_945_000), token_account(key.pubkey(), mint, 10_000_000)]
    value = {"err": None, "accounts": after, "innerInstructions": [{"instructions": [
        {"programIdIndex": 1, "accounts": [0], "data": base58.b58encode(b"\x04").decode()}
    ]}]}
    with pytest.raises(trader.TradeError, match="suspicious token"):
        trader._validate_simulation(value, keys, ["wallet", "target"], before,
                                    key.pubkey(), intent(mint), cfg, 6)


def parsed_account(address, wallet, mint, amount="0"):
    return {"pubkey": str(address), "account": {"owner": trader.TOKEN_PROGRAM, "data": {
        "parsed": {"type": "account", "info": {"owner": str(wallet), "mint": str(mint),
                    "tokenAmount": {"amount": amount}}}}}}


def test_monitor_excludes_accounts_not_in_transaction(monkeypatch, live):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    target = str(ata(key.pubkey(), mint))
    excluded = Pubkey.new_unique()
    calls = []
    def rpc(method, params, cfg):
        calls.append((method, params))
        if method == "getAccountInfo":
            return {"value": mint_account()}
        if method == "getTokenAccountsByOwner":
            return {"value": [parsed_account(excluded, key.pubkey(), Pubkey.new_unique(), "50")]
                    if params[1]["programId"] == trader.TOKEN_PROGRAM else []}
        if method == "getMultipleAccounts":
            assert params[0] == [str(key.pubkey()), target]
            return {"value": [wallet_account(), None]}
        raise AssertionError(method)
    monkeypatch.setattr(trader, "_rpc", rpc)
    addresses, _, _ = trader._monitor_accounts(key.pubkey(), intent(mint), cfg,
                                              [str(key.pubkey()), str(mint), target])
    assert str(excluded) not in addresses
    assert len(addresses) == 2


def test_percentage_sell_refuses_unmonitored_target_holdings(monkeypatch, live):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    def rpc(method, params, cfg):
        if method == "getAccountInfo":
            return {"value": mint_account()}
        if method == "getTokenAccountsByOwner":
            return {"value": [parsed_account(Pubkey.new_unique(), key.pubkey(), mint, "50")]}
        raise AssertionError(method)
    monkeypatch.setattr(trader, "_rpc", rpc)
    with pytest.raises(trader.TradeError, match="omits"):
        trader._monitor_accounts(key.pubkey(), intent(mint, "sell", "100%"), cfg,
                                 [str(key.pubkey()), str(mint), str(ata(key.pubkey(), mint))])


def test_monitor_rejects_more_than_100_accounts(monkeypatch, live):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    many = [Pubkey.new_unique() for _ in range(100)]
    def rpc(method, params, cfg):
        if method == "getAccountInfo":
            return {"value": mint_account()}
        if method == "getTokenAccountsByOwner":
            return {"value": [parsed_account(address, key.pubkey(), mint) for address in many]}
        raise AssertionError(method)
    monkeypatch.setattr(trader, "_rpc", rpc)
    with pytest.raises(trader.TradeError, match="Too many"):
        trader._monitor_accounts(key.pubkey(), intent(mint), cfg,
                                 [str(key.pubkey()), str(mint)] + [str(address) for address in many])


def test_token_2022_wallet_accounts_fail_closed(monkeypatch, live):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    def rpc(method, params, cfg):
        if method == "getAccountInfo":
            return {"value": mint_account()}
        if method == "getTokenAccountsByOwner":
            return {"value": [] if params[1]["programId"] == trader.TOKEN_PROGRAM else [{}]}
        raise AssertionError(method)
    monkeypatch.setattr(trader, "_rpc", rpc)
    with pytest.raises(trader.TradeError, match="Token-2022"):
        trader._monitor_accounts(key.pubkey(), intent(mint), cfg,
                                 [str(key.pubkey()), str(mint), str(ata(key.pubkey(), mint))])


@pytest.mark.parametrize("owner,raw", [(trader.SYSTEM_PROGRAM, b"nonce state"),
                                       (trader.TOKEN_2022_PROGRAM, b"state"),
                                       (str(Pubkey.new_unique()), b"wallet asset")])
def test_writable_unverified_assets_reject_before_signing(monkeypatch, live, owner, raw):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    keys = [str(pubkey) for pubkey in tx.message.account_keys]
    # Even explicitly trusted owners do not prove wallet asset authority layouts.
    cfg = replace(cfg, allowed_program_ids=cfg.allowed_program_ids + (owner,))
    monkeypatch.setattr(trader, "_rpc", lambda method, params, cfg:
                        {"value": [account(owner, raw) for _ in params[0]]})
    with pytest.raises(trader.TradeError, match="Unsupported"):
        trader._validate_writable_accounts(tx, keys, [str(key.pubkey())], key.pubkey(), cfg)


def test_confirmed_metadata_retry_eventually_reconciles(monkeypatch, live):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    calls = []
    def rpc(method, params, config):
        if method == "getSignatureStatuses":
            return {"value": [{"err": None, "confirmationStatus": "finalized"}]}
        if method == "getTransaction":
            calls.append(method)
            return None if len(calls) == 1 else executed("s", key.pubkey(), mint)
        raise AssertionError("Confirmed trades must not be declared expired")
    monkeypatch.setattr(trader, "_rpc", rpc)
    result = trader._confirm("s", Hash.new_unique(), intent(mint), key.pubkey(), cfg)
    assert result and len(calls) == 2


@pytest.mark.parametrize("change", [
    {"price_sol": None}, {"price_observed_at": 1},
    {"price_observed_at": time.time() + 100}, {"price_sol": float("nan")},
])
def test_live_requires_fresh_quote_before_provider(monkeypatch, live, change):
    token = paper_token(**change)
    monkeypatch.setattr(trader, "get_pumpportal_transaction", lambda *a, **k: pytest.fail("provider called"))
    with pytest.raises(trader.TradeError):
        trader.trade_local(token=token, on_submit=lambda _: None)


def test_live_sell_without_quote_or_recorded_quantity_never_requests(monkeypatch, live):
    monkeypatch.setattr(trader, "get_pumpportal_transaction", lambda *a, **k: pytest.fail("provider called"))
    for token in ({"mint": str(Pubkey.new_unique()), "quantity": 10}, paper_token(quantity=None)):
        with pytest.raises(trader.TradeError):
            seller.sell_token(token, on_submit=lambda _: None)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_dust_simulated_output_cannot_broadcast(monkeypatch, live, side):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program, side=side)
    def change(value):
        if side == "buy":
            value["accounts"][1] = token_account(key.pubkey(), mint, 1)
        else:
            value["accounts"][0] = wallet_account(1_000_000_001)
    _, calls = install_live_rpc(monkeypatch, cfg, key, tx, mint, side=side, simulation_change=change)
    with pytest.raises(trader.TradeError, match="minimum"):
        submit(tx, cfg, key, intent(mint, side, .01 if side == "buy" else "100%"))
    assert not any(method == "sendTransaction" for method, _ in calls)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_dust_executed_output_remains_pending(live, side):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    tx = executed("s", key.pubkey(), mint, side=side,
                  quantity=1 if side == "buy" else 10_000_000,
                  new_sol=None if side == "buy" else 1_000_000_001)
    with pytest.raises(trader.TradePending):
        trader._parse_execution(tx, "s", str(mint), side, key.pubkey(), cfg,
                                intent(mint, side, .01 if side == "buy" else "100%"))


def test_allowed_custom_program_without_decoder_is_rejected(monkeypatch, live):
    cfg, key, _ = live
    mint, custom = Pubkey.new_unique(), Pubkey.new_unique()
    cfg = settings(monkeypatch, mode="live", enable_live_trading=True, private_key=str(key),
                   allowed_program_ids=(str(custom),))
    with pytest.raises(trader.TradeError, match="economic decoder"):
        submit(transaction(key.pubkey(), mint, custom), cfg, key, intent(mint))


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_encoded_dust_output_rejects_even_if_simulation_would_claim_good_fill(monkeypatch, live, side):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program, side=side)
    instructions = list(tx.message.instructions)
    bad = instructions[0 if side == "buy" else 1]
    from solders.instruction import CompiledInstruction
    data = (b"\x0c" + (1).to_bytes(8, "little") + b"\x06" if side == "buy"
            else (2).to_bytes(4, "little") + (1).to_bytes(8, "little"))
    instructions[0 if side == "buy" else 1] = CompiledInstruction(bad.program_id_index, data, bytes(bad.accounts))
    message = MessageV0(tx.message.header, tx.message.account_keys, tx.message.recent_blockhash,
                        instructions, [])
    tx = VersionedTransaction(message, [NullSigner(key.pubkey())])
    _, calls = install_live_rpc(monkeypatch, cfg, key, tx, mint, side=side)
    with pytest.raises(trader.TradeError, match="economic bounds"):
        submit(tx, cfg, key, intent(mint, side, .01 if side == "buy" else "100%"))
    assert not any(method in ("simulateTransaction", "sendTransaction") for method, _ in calls)


@pytest.mark.parametrize("authority", ["owner", "delegate", "close", "mint", "freeze"])
def test_unmonitored_signer_authorized_spl_asset_is_rejected(monkeypatch, live, authority):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program)
    foreign = counterparty(mint)
    address = str(ata(foreign, mint))
    if authority in ("mint", "freeze"):
        raw = bytearray(trader._account_data(mint_account()))
        offset, key_offset = (0, 4) if authority == "mint" else (46, 50)
        raw[offset:offset + 4] = (1).to_bytes(4, "little")
        raw[key_offset:key_offset + 32] = bytes(key.pubkey())
    else:
        raw = bytearray(trader._account_data(token_account(foreign, mint, 10_000_000)))
        if authority == "owner":
            raw[32:64] = bytes(key.pubkey())
        else:
            offset, key_offset = (72, 76) if authority == "delegate" else (129, 133)
            raw[offset:offset + 4] = (1).to_bytes(4, "little")
            raw[key_offset:key_offset + 32] = bytes(key.pubkey())
    def rpc(method, params, cfg):
        return {"value": [account(trader.TOKEN_PROGRAM, raw) if item == address else None
                          for item in params[0]]}
    monkeypatch.setattr(trader, "_rpc", rpc)
    with pytest.raises(trader.TradeError, match="authorized"):
        trader._validate_writable_accounts(tx, [str(item) for item in tx.message.account_keys],
                                           [str(key.pubkey()), str(ata(key.pubkey(), mint))], key.pubkey(), cfg)


@pytest.mark.parametrize("available", [True, False])
def test_expired_blockhash_null_history_checks_execution_metadata(monkeypatch, live, available):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    calls = []
    def rpc(method, params, cfg):
        calls.append(method)
        if method == "getSignatureStatuses":
            return {"value": [None]}
        if method == "isBlockhashValid":
            return {"value": False}
        if method == "getTransaction":
            return executed("s", key.pubkey(), mint) if available else None
        raise AssertionError(method)
    monkeypatch.setattr(trader, "_rpc", rpc)
    if available:
        assert trader._confirm("s", Hash.new_unique(), intent(mint), key.pubkey(), cfg).quantity == 10
    else:
        with pytest.raises(trader.TradePending):
            trader._confirm("s", Hash.new_unique(), intent(mint), key.pubkey(), cfg)
    assert "getTransaction" in calls


@pytest.mark.parametrize("recorded", [9, 11])
def test_full_wallet_sell_rejects_holdings_different_from_recorded_position(monkeypatch, live, recorded):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program, side="sell")
    _, calls = install_live_rpc(monkeypatch, cfg, key, tx, mint, side="sell")
    expected = replace(intent(mint, "sell", "100%"), expected_position_quantity=recorded)
    with pytest.raises(trader.TradeError, match="Full wallet"):
        submit(tx, cfg, key, expected)
    assert not any(method in ("simulateTransaction", "sendTransaction") for method, _ in calls)


@pytest.mark.parametrize("raw_quantity", [9_000_000, 11_000_000])
def test_confirmed_sell_compares_recorded_quantity_not_full_metadata_balance(live, raw_quantity):
    cfg, key, _ = live
    mint = Pubkey.new_unique()
    tx = executed("s", key.pubkey(), mint, side="sell", quantity=raw_quantity)
    with pytest.raises(trader.TradePending):
        trader._parse_execution(tx, "s", str(mint), "sell", key.pubkey(), cfg,
                                intent(mint, "sell", "100%"))


def test_nonpositive_minimum_sell_proceeds_rejects_before_provider(monkeypatch, live):
    monkeypatch.setattr(trader, "get_pumpportal_transaction", lambda *a, **k: pytest.fail("provider called"))
    with pytest.raises(trader.TradeError, match="minimum net SOL"):
        seller.sell_token(paper_token(price_sol=.00000001), on_submit=lambda _: None)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_live_adapter_carries_reference_quote_and_recorded_position(monkeypatch, live, side):
    token = paper_token()
    captured = []
    monkeypatch.setattr(trader, "get_pumpportal_transaction", lambda *a, **k: b"mock-wire")
    def send(*args, expected, on_submit):
        captured.append(expected)
        return "mock-result"
    monkeypatch.setattr(trader, "sign_and_send_transaction", send)
    assert trader.trade_local(token=token, side=side, on_submit=lambda _: None) == "mock-result"
    assert captured[0].reference_price_sol == token["price_sol"]
    assert captured[0].price_observed_at == token["price_observed_at"]
    assert captured[0].expected_position_quantity == (token["quantity"] if side == "sell" else None)


@pytest.mark.parametrize("data", [b"\x03", b"\x0c" + bytes(8), b"\x10"])
def test_undecoded_token_limit_formats_fail_closed(monkeypatch, live, data):
    cfg, key, program = live
    mint = Pubkey.new_unique()
    tx = transaction(key.pubkey(), mint, program, data=data)
    _, calls = install_live_rpc(monkeypatch, cfg, key, tx, mint)
    with pytest.raises(trader.TradeError, match="trade-limit format"):
        submit(tx, cfg, key, intent(mint))
    assert not any(method in ("simulateTransaction", "sendTransaction") for method, _ in calls)
