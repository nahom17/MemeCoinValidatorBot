"""Bounded trading adapter; paper mode never constructs or sends a transaction.

 Live execution is deliberately narrow: allowlisted fixed SPL/System transfers, a
 single wallet signer, static account keys, existing ordinary SPL accounts and a
 fresh reference quote. Custom programs have no economic decoder and are rejected
 even when allowlisted. Address tables, Token-2022, closed accounts, writable
 non-token program assets and mutable pool/DEX routes are unsupported. Fixed
 transfers still need valid on-chain authorities; this is not general DEX validation.
 Simulation checks one bank state, not a guarantee of execution or protection from
 a malicious RPC. Use a dedicated, low-balance wallet and a trustworthy RPC. The caller
 must durably persist ``on_submit(signature)`` before a broadcast is attempted.
"""
from __future__ import annotations

import base64
import math
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from numbers import Real

import requests
from solders.errors import BincodeError, SignerError
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import SanitizeError, TransactionError, VersionedTransaction

from bot.config import get_settings

LAMPORTS_PER_SOL = 1_000_000_000
SYSTEM_PROGRAM = "11111111111111111111111111111111"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ASSOCIATED_TOKEN_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
PUMPPORTAL_URL = "https://pumpportal.fun/api/trade-local"
MAX_MONITORED_ACCOUNTS = 100


@dataclass(frozen=True)
class TradeResult:
    signature: str
    status: str
    side: str
    mint: str
    mode: str
    quantity: float
    sol_amount: float
    price: float
    error: str | None = None

    def __bool__(self):
        return self.status == "confirmed"


class TradeError(Exception):
    """Definitive rejection/failure. A pending submission must not be retried."""

    def __init__(self, message, *, signature=None, status="failed"):
        super().__init__(message)
        self.signature = signature
        self.status = status
        self.definitively_failed = status != "pending"


class TradePending(TradeError):
    """Submission outcome uncertain; retain signature and reconcile, never rebuy."""

    def __init__(self, signature, message="Trade outcome is pending reconciliation"):
        super().__init__(message, signature=signature, status="pending")


@dataclass(frozen=True)
class TradeIntent:
    side: str
    mint: str
    amount: float | str
    denominated_in_sol: bool
    public_key: str | None = None
    reference_price_sol: float | None = None
    price_observed_at: float | None = None
    expected_position_quantity: float | None = None


class _RPCError(TradeError):
    def __init__(self, method, code=None):
        super().__init__(f"RPC {method} failed")
        self.code = code


def _number(value, name, *, zero=False):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TradeError(f"{name} must be a finite number")
    value = float(value)
    if not math.isfinite(value) or (value < 0 if zero else value <= 0):
        raise TradeError(f"{name} must be {'nonnegative' if zero else 'positive'} and finite")
    return value


def _pubkey(value, name):
    try:
        return Pubkey.from_string(str(value))
    except (ValueError, TypeError):
        raise TradeError(f"Invalid {name}") from None


def _live_settings(private_key=None):
    cfg = get_settings()
    try:
        cfg.validate_live()
    except (ValueError, TypeError):
        raise TradeError("Live trading is disabled or its configuration is invalid") from None
    if cfg.mode != "live" or cfg.enable_live_trading is not True or not cfg.allowed_program_ids:
        raise TradeError("Live trading requires explicit mode, enable flag and program allowlist")
    try:
        configured_key = Keypair.from_base58_string(cfg.private_key)
        key = Keypair.from_base58_string(private_key or cfg.private_key)
    except (ValueError, TypeError):
        raise TradeError("Invalid live wallet key") from None
    if key.pubkey() != configured_key.pubkey():
        raise TradeError("Live wallet must match the explicitly configured wallet")
    for program in cfg.allowed_program_ids:
        _pubkey(program, "allowed program ID")
    return cfg, key


def _timeout(cfg):
    return min(_number(cfg.http_timeout, "HTTP timeout"), 30.0)


def _rpc(method, params, cfg):
    """Check transport, HTTP, JSON and JSON-RPC envelopes without leaking secrets."""
    try:
        response = requests.post(
            cfg.rpc_url,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            timeout=_timeout(cfg),
        )
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError, TypeError):
        raise _RPCError(method) from None
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or body.get("id") != 1:
        raise _RPCError(method)
    if "error" in body:
        error = body["error"]
        raise _RPCError(method, error.get("code") if isinstance(error, dict) else None)
    if "result" not in body:
        raise _RPCError(method)
    return body["result"]


def _trade_parameters(cfg, side, mint, amount, denominated_in_sol):
    if side not in ("buy", "sell"):
        raise TradeError("Action must be buy or sell")
    _pubkey(mint, "token mint")
    if not isinstance(denominated_in_sol, bool):
        raise TradeError("denominated_in_sol must be a boolean")
    if side == "buy" and not denominated_in_sol:
        raise TradeError("Unsupported buy denomination; use a bounded SOL amount")
    if side == "sell" and denominated_in_sol:
        raise TradeError("Unsupported sell denomination; specify tokens or a percentage")
    if denominated_in_sol:
        amount = _number(amount, "SOL amount")
        if amount > _number(cfg.max_trade_sol, "maximum trade SOL"):
            raise TradeError("SOL amount exceeds the maximum trade limit")
    elif isinstance(amount, str):
        if not amount.endswith("%"):
            raise TradeError("Token amount string must be a percentage")
        try:
            percentage = float(amount[:-1])
        except ValueError:
            raise TradeError("Invalid token percentage") from None
        if not math.isfinite(percentage) or not 0 < percentage <= 100:
            raise TradeError("Token percentage must be between zero and 100")
    else:
        amount = _number(amount, "token amount")
    return str(mint), amount


def get_pumpportal_transaction(public_key, action, mint, amount,
                               denominated_in_sol=True, slippage=None,
                               priority_fee=None, pool="auto"):
    """Retrieve unsigned bytes only in explicitly enabled live mode.

    PumpPortal expects human SOL, not lamports. Percentage strings remain strings.
    """
    cfg, key = _live_settings()
    wallet = _pubkey(public_key, "public key")
    if wallet != key.pubkey():
        raise TradeError("Public key does not match the configured wallet")
    mint, amount = _trade_parameters(cfg, action, mint, amount, denominated_in_sol)
    if str(wallet) == mint:
        raise TradeError("Mint must not be the wallet")
    slip = _number(cfg.slippage_pct if slippage is None else slippage, "slippage", zero=True)
    fee = _number(cfg.priority_fee_sol if priority_fee is None else priority_fee,
                  "priority fee", zero=True)
    if slip > cfg.slippage_pct or slip >= 100:
        raise TradeError("Slippage exceeds configured limit")
    if fee > cfg.priority_fee_sol or fee > cfg.max_fee_sol:
        raise TradeError("Priority fee exceeds configured limit")
    if pool != "auto":
        raise TradeError("Unsupported pool; only auto is supported")
    payload = {
        "publicKey": str(wallet), "action": action, "mint": mint, "amount": amount,
        "denominatedInSol": "true" if denominated_in_sol else "false",
        "slippage": slip, "priorityFee": fee, "pool": pool,
    }
    try:
        response = requests.post(PUMPPORTAL_URL, data=payload, timeout=_timeout(cfg))
        response.raise_for_status()
        content = response.content
    except requests.RequestException:
        raise TradeError("Transaction provider request failed before submission") from None
    if not isinstance(content, bytes) or not content or len(content) > 1232:
        raise TradeError("Transaction provider returned unsupported transaction bytes")
    return content


def _intent(expected, wallet, cfg):
    if isinstance(expected, TradeIntent):
        intent = expected
    elif isinstance(expected, Mapping):
        try:
            intent = TradeIntent(
                side=expected.get("side", expected.get("action")), mint=expected["mint"],
                amount=expected["amount"], denominated_in_sol=expected["denominated_in_sol"],
                public_key=expected.get("public_key", expected.get("wallet")),
                reference_price_sol=expected.get("reference_price_sol"),
                price_observed_at=expected.get("price_observed_at"),
                expected_position_quantity=expected.get("expected_position_quantity"),
            )
        except (KeyError, TypeError):
            raise TradeError("Complete expected trade intent is required") from None
    else:
        raise TradeError("Expected trade intent is required before signing")
    mint, amount = _trade_parameters(cfg, intent.side, intent.mint, intent.amount,
                                     intent.denominated_in_sol)
    if intent.public_key is not None and _pubkey(intent.public_key, "intent wallet") != wallet:
        raise TradeError("Expected wallet does not match signer")
    if mint == str(wallet):
        raise TradeError("Mint must not be the wallet")
    price = _number(intent.reference_price_sol, "reference SOL/token price")
    observed = _number(intent.price_observed_at, "price observation timestamp")
    age = time.time() - observed
    if age < -1 or age > cfg.quote_max_age:
        raise TradeError("Live reference quote is stale or has an invalid timestamp")
    held = (_number(intent.expected_position_quantity, "recorded position quantity")
            if intent.side == "sell" else None)
    normalized = TradeIntent(intent.side, mint, amount, intent.denominated_in_sol,
                             str(wallet), price, observed, held)
    _economic_minimum(normalized, cfg)
    return normalized


def _sale_quantity(intent):
    held = _number(intent.expected_position_quantity, "recorded position quantity")
    quantity = (held * float(intent.amount[:-1]) / 100
                if isinstance(intent.amount, str) else float(intent.amount))
    if quantity > held:
        raise TradeError("Sell quantity exceeds the recorded position")
    return quantity


def _economic_minimum(intent, cfg):
    price = _number(intent.reference_price_sol, "reference SOL/token price")
    if intent.side == "buy":
        return _number(float(intent.amount) / (price * (1 + cfg.slippage_pct / 100)),
                       "minimum token output")
    return _number(_sale_quantity(intent) * price * (1 - cfg.slippage_pct / 100)
                   - cfg.max_fee_sol, "minimum net SOL output")


def _check_instruction(program, data, allowed):
    if program not in allowed:
        raise TradeError("Transaction invokes a program outside the explicit allowlist")
    # Reject direct authority changes, approvals, closures, nonce operations and
    # unsupported Token-2022 extensions even if a user trusted their program ID.
    if program == TOKEN_2022_PROGRAM:
        raise TradeError("Unsupported Token-2022 route")
    if program == TOKEN_PROGRAM and (not data or data[0] not in (1, 3, 12, 16, 17, 18)):
        raise TradeError("Unsupported or suspicious token instruction")
    if program == SYSTEM_PROGRAM and (len(data) < 4 or int.from_bytes(data[:4], "little") != 2):
        raise TradeError("Unsupported or suspicious system instruction")
    if program not in (TOKEN_PROGRAM, SYSTEM_PROGRAM):
        raise TradeError("Unsupported trade-limit format; custom program has no economic decoder")


def _validate_message(tx, wallet, intent, cfg):
    try:
        tx.sanitize()
        message = tx.message
        keys = [str(key) for key in message.account_keys]
        if getattr(message, "address_table_lookups", ()):
            raise TradeError("Unsupported address-table route; static verified accounts are required")
        if message.header.num_required_signatures != 1 or not keys or keys[0] != str(wallet):
            raise TradeError("Fee payer and only required signer must be the configured wallet")
        if message.header.num_readonly_signed_accounts != 0:
            raise TradeError("Wallet fee payer must be writable")
        if intent.mint not in keys:
            raise TradeError("Expected mint is missing from the transaction account keys")
        allowed = set(cfg.allowed_program_ids)
        for ix in message.instructions:
            if ix.program_id_index >= len(keys) or any(index >= len(keys) for index in ix.accounts):
                raise TradeError("Unsupported transaction account index")
            _check_instruction(keys[ix.program_id_index], bytes(ix.data), allowed)
        if not message.instructions:
            raise TradeError("Transaction contains no trade instructions")
    except TradeError:
        raise
    except (SanitizeError, TransactionError, ValueError, TypeError, IndexError, AttributeError):
        raise TradeError("Malformed versioned transaction") from None
    return keys


def _account_data(account):
    try:
        data = account["data"]
        if not isinstance(data, list) or len(data) != 2 or data[1] != "base64":
            raise ValueError
        return base64.b64decode(data[0], validate=True)
    except (KeyError, TypeError, ValueError):
        raise TradeError("Unsupported account encoding") from None


def _lamports(account):
    if not isinstance(account, dict):
        raise TradeError("Missing wallet account")
    value = account.get("lamports")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TradeError("Unsupported wallet balance")
    if account.get("owner") != SYSTEM_PROGRAM or account.get("executable") is not False:
        raise TradeError("Unsupported wallet account owner")
    return value


def _token_account(account, wallet, mint=None):
    if not isinstance(account, dict) or account.get("owner") != TOKEN_PROGRAM:
        raise TradeError("Unsupported token account program or missing account")
    raw = _account_data(account)
    if len(raw) != 165 or raw[108] != 1 or account.get("executable") is not False:
        raise TradeError("Unsupported token account layout or state")
    if str(Pubkey.from_bytes(raw[32:64])) != str(wallet):
        raise TradeError("Token account is not owned by the expected wallet")
    token_mint = str(Pubkey.from_bytes(raw[:32]))
    if mint is not None and token_mint != mint:
        raise TradeError("Token account mint does not match intent")
    return token_mint, int.from_bytes(raw[64:72], "little"), raw


def _monitor_accounts(wallet, intent, cfg, keys):
    mint_result = _rpc("getAccountInfo", [intent.mint, {"encoding": "base64", "commitment": "confirmed"}], cfg)
    if not isinstance(mint_result, dict) or not isinstance(mint_result.get("value"), dict):
        raise TradeError("Expected mint account is missing")
    mint_account = mint_result["value"]
    if mint_account.get("owner") != TOKEN_PROGRAM:
        raise TradeError("Unsupported mint program; only ordinary SPL is verified")
    mint_data = _account_data(mint_account)
    if len(mint_data) != 82 or mint_data[45] != 1:
        raise TradeError("Unsupported mint layout")
    decimals = mint_data[44]
    addresses = []
    expected_mints = {}
    for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        result = _rpc("getTokenAccountsByOwner", [str(wallet), {"programId": program},
                      {"encoding": "jsonParsed", "commitment": "confirmed"}], cfg)
        if not isinstance(result, dict) or not isinstance(result.get("value"), list):
            raise TradeError("Unsupported wallet token account response")
        if program == TOKEN_2022_PROGRAM and result["value"]:
            raise TradeError("Unsupported wallet Token-2022 accounts")
        for entry in result["value"]:
            try:
                address = str(_pubkey(entry["pubkey"], "wallet token account"))
                account = entry["account"]
                parsed = account["data"]["parsed"]
                info = parsed["info"]
                if (account["owner"] != TOKEN_PROGRAM or parsed["type"] != "account"
                        or info["owner"] != str(wallet) or address in addresses):
                    raise ValueError
                if address not in keys:
                    # A transaction cannot change an account absent from its keys.
                    # A percentage sell must not silently leave excluded holdings.
                    if info["mint"] == intent.mint and intent.side == "sell":
                        raw_amount = info["tokenAmount"]["amount"]
                        if not isinstance(raw_amount, str) or not raw_amount.isdigit() or int(raw_amount) > 0:
                            raise TradeError("Sell route omits existing target token holdings")
                    continue
                expected_mints[address] = str(_pubkey(info["mint"], "wallet token mint"))
                addresses.append(address)
            except (KeyError, TypeError, ValueError):
                raise TradeError("Unsupported parsed wallet token account") from None
            if len(addresses) + 1 > MAX_MONITORED_ACCOUNTS:
                raise TradeError("Too many monitored wallet accounts")
    ata = str(Pubkey.find_program_address(
        [bytes(wallet), bytes(Pubkey.from_string(TOKEN_PROGRAM)), bytes(Pubkey.from_string(intent.mint))],
        Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM),
    )[0])
    if ata not in addresses and ata in keys:
        addresses.append(ata)
        expected_mints[ata] = intent.mint
    if not any(expected_mints[address] == intent.mint for address in addresses):
        raise TradeError("Transaction has no verifiable target wallet token account")
    addresses.insert(0, str(wallet))
    if len(addresses) > MAX_MONITORED_ACCOUNTS:
        raise TradeError("Too many monitored wallet accounts")
    result = _rpc("getMultipleAccounts", [addresses, {"encoding": "base64", "commitment": "confirmed"}], cfg)
    if not isinstance(result, dict) or not isinstance(result.get("value"), list) or len(result["value"]) != len(addresses):
        raise TradeError("Incomplete wallet account snapshot")
    accounts = result["value"]
    _lamports(accounts[0])
    for address, account in zip(addresses[1:], accounts[1:]):
        if account is None and address == ata:
            continue
        _token_account(account, wallet, expected_mints[address])
    if intent.side == "sell":
        full_target = sum(_token_account(account, wallet)[1]
                          for account in accounts[1:] if account is not None
                          and _token_account(account, wallet)[0] == intent.mint)
        if abs(full_target - intent.expected_position_quantity * (10 ** decimals)) > 1:
            raise TradeError("Full wallet target balance differs from recorded position quantity")
    return addresses, accounts, decimals


def _validate_writable_accounts(tx, keys, addresses, wallet, cfg):
    message = tx.message
    if hasattr(message, "is_maybe_writable"):
        writable = [key for index, key in enumerate(keys) if message.is_maybe_writable(index)]
    else:
        header = message.header
        signed_end = header.num_required_signatures - header.num_readonly_signed_accounts
        unsigned_end = len(keys) - header.num_readonly_unsigned_accounts
        writable = [key for index, key in enumerate(keys)
                    if index < signed_end or header.num_required_signatures <= index < unsigned_end]
    if len(writable) > MAX_MONITORED_ACCOUNTS:
        raise TradeError("Too many writable transaction accounts")
    result = _rpc("getMultipleAccounts", [writable, {"encoding": "base64", "commitment": "confirmed"}], cfg)
    if not isinstance(result, dict) or not isinstance(result.get("value"), list) or len(result["value"]) != len(writable):
        raise TradeError("Incomplete writable account snapshot")
    for address, account in zip(writable, result["value"]):
        if account is None:
            continue
        if not isinstance(account, dict):
            raise TradeError("Unsupported writable account")
        owner = account.get("owner")
        if owner == TOKEN_2022_PROGRAM:
            raise TradeError("Unsupported writable Token-2022 account")
        if owner == SYSTEM_PROGRAM:
            if _account_data(account):
                raise TradeError("Unsupported writable system/nonce asset")
        elif owner == TOKEN_PROGRAM:
            raw = _account_data(account)
            if len(raw) == 165:
                authorities = [raw[32:64]]
                for offset, key_offset in ((72, 76), (129, 133)):
                    option = int.from_bytes(raw[offset:offset + 4], "little")
                    if option not in (0, 1):
                        raise TradeError("Unsupported SPL authority option")
                    if option:
                        authorities.append(raw[key_offset:key_offset + 32])
                if bytes(wallet) in authorities and address not in addresses:
                    raise TradeError("Signer-authorized token account missing from monitoring snapshot")
            elif len(raw) == 82:
                for offset, key_offset in ((0, 4), (46, 50)):
                    option = int.from_bytes(raw[offset:offset + 4], "little")
                    if option not in (0, 1):
                        raise TradeError("Unsupported SPL mint authority option")
                    if option and raw[key_offset:key_offset + 32] == bytes(wallet):
                        raise TradeError("Unsupported writable signer-authorized mint")
            else:
                raise TradeError("Unsupported writable SPL asset")
        else:
            # An allowlist trusts executable code, not arbitrary asset layouts.
            # Without decoding ownership/authorities we cannot prove that a
            # mutable stake, pool or other program account is not a wallet asset.
            raise TradeError("Unsupported writable non-token program asset")
    return dict(zip(writable, result["value"]))


def _validate_economic_instructions(tx, keys, snapshot, wallet, intent, cfg, decimals):
    """Only fixed ordinary SPL/System transfers, not pool or general DEX routes.

    Encoded consideration must meet the bounds independently of simulation. These
    instructions remain subject to Solana authority/signature checks; this decoder
    does not make a foreign authority signable by the sole wallet signer.
    """
    token_delta = sol_delta = 0
    for ix in tx.message.instructions:
        program, data = keys[ix.program_id_index], bytes(ix.data)
        accounts = [keys[index] for index in ix.accounts]
        if program == SYSTEM_PROGRAM and len(data) == 12 and len(accounts) == 2:
            amount = int.from_bytes(data[4:], "little")
            if str(wallet) not in accounts:
                raise TradeError("Unsupported unrelated system transfer")
            sol_delta += amount * ((accounts[1] == str(wallet)) - (accounts[0] == str(wallet)))
        elif program == TOKEN_PROGRAM and data and (
                (data[0] == 3 and len(data) == 9 and len(accounts) == 3)
                or (data[0] == 12 and len(data) == 10 and len(accounts) == 4)):
            source, destination = accounts[0], accounts[2 if data[0] == 12 else 1]
            if data[0] == 12 and (accounts[1] != intent.mint or data[9] != decimals):
                raise TradeError("Encoded transfer mint/decimals differs from intent")
            ownership = []
            for address in (source, destination):
                account = snapshot.get(address)
                if not isinstance(account, dict) or account.get("owner") != TOKEN_PROGRAM:
                    raise TradeError("Fixed transfer requires existing ordinary SPL accounts")
                raw = _account_data(account)
                if len(raw) != 165 or raw[108] != 1 or raw[:32] != bytes(Pubkey.from_string(intent.mint)):
                    raise TradeError("Unsupported fixed transfer token account")
                ownership.append(raw[32:64] == bytes(wallet))
            if not any(ownership):
                raise TradeError("Unsupported unrelated token transfer")
            amount = int.from_bytes(data[1:9], "little")
            token_delta += amount * (ownership[1] - ownership[0])
        else:
            raise TradeError("Unsupported trade-limit format; only fixed transfers are decoded")
    minimum = _economic_minimum(intent, cfg)
    if intent.side == "buy":
        budget = float(intent.amount) * (1 + cfg.slippage_pct / 100)
        if token_delta / (10 ** decimals) < minimum or not 0 < -sol_delta / LAMPORTS_PER_SOL <= budget:
            raise TradeError("Encoded transfers violate buy economic bounds")
    elif (abs(-token_delta - _sale_quantity(intent) * (10 ** decimals)) > 1
          or sol_delta / LAMPORTS_PER_SOL - cfg.max_fee_sol < minimum):
        raise TradeError("Encoded transfers violate sell economic bounds")


def _validate_simulation(value, keys, addresses, before, wallet, intent, cfg, decimals):
    if not isinstance(value, dict) or "err" not in value or value["err"] is not None:
        raise TradeError("Transaction simulation failed")
    after = value.get("accounts")
    if not isinstance(after, list) or len(after) != len(before):
        raise TradeError("Simulation did not return all monitored accounts")
    # Inner instructions must also be trusted. Parsed instruction payloads are
    # unsupported: RPC was explicitly asked for binary instructions.
    import base58
    inner = value.get("innerInstructions")
    if inner is not None and not isinstance(inner, list):
        raise TradeError("Unsupported simulation inner instructions")
    for group in inner or []:
        try:
            if not isinstance(group, dict) or not isinstance(group.get("instructions"), list):
                raise TypeError
            for ix in group["instructions"]:
                index = ix["programIdIndex"]
                if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(keys):
                    raise ValueError
                program = keys[index]
                data = base58.b58decode(ix["data"])
                _check_instruction(program, data, set(cfg.allowed_program_ids))
        except (KeyError, IndexError, TypeError, ValueError):
            raise TradeError("Unsupported simulation inner instructions") from None
    old_sol, new_sol = _lamports(before[0]), _lamports(after[0])
    loss = (old_sol - new_sol) / LAMPORTS_PER_SOL
    max_fee = _number(cfg.max_fee_sol, "maximum fee", zero=True)
    if intent.side == "buy":
        budget = float(intent.amount) * (1 + cfg.slippage_pct / 100) + max_fee
        if loss <= 0 or loss > budget + 1e-9:
            raise TradeError("Simulation SOL balance change violates buy budget")
    elif loss > max_fee + 1e-9 or new_sol <= old_sol:
        raise TradeError("Simulation SOL balance change violates sell proceeds/fee bound")
    prior_target = post_target = 0
    for address, old, new in zip(addresses[1:], before[1:], after[1:]):
        if old is None and new is None:
            continue
        old_mint, old_amount, old_raw = _token_account(old, wallet) if old else (intent.mint, 0, None)
        new_mint, new_amount, new_raw = _token_account(new, wallet)
        if old_mint != new_mint:
            raise TradeError("Simulation changes token account identity")
        if old_raw and (old_raw[:64] != new_raw[:64] or old_raw[72:] != new_raw[72:]):
            raise TradeError("Simulation changes token account authority or state")
        if not old_raw and (any(new_raw[72:108]) or any(new_raw[121:165])):
            raise TradeError("New token account has unsupported delegate or close authority")
        if old_mint == intent.mint:
            prior_target += old_amount
            post_target += new_amount
        elif new_amount < old_amount:
            raise TradeError("Simulation reduces unrelated wallet token holdings")
    delta = post_target - prior_target
    if intent.side == "buy" and delta <= 0:
        raise TradeError("Simulation does not increase expected target tokens")
    minimum = _economic_minimum(intent, cfg)
    if intent.side == "buy" and delta / (10 ** decimals) < minimum:
        raise TradeError("Simulation violates minimum token output")
    if intent.side == "sell":
        if -loss + 1e-12 < minimum:
            raise TradeError("Simulation violates minimum net SOL output")
        if delta >= 0:
            raise TradeError("Simulation does not decrease expected target tokens")
        if abs(prior_target - intent.expected_position_quantity * (10 ** decimals)) > 1:
            raise TradeError("Simulation wallet holdings differ from recorded position quantity")
        expected_raw = _sale_quantity(intent) * (10 ** decimals)
        if abs(-delta - expected_raw) > 1:
            raise TradeError("Simulation sell quantity differs from expected intent")


def _status(signature, cfg):
    result = _rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}], cfg)
    if not isinstance(result, dict) or not isinstance(result.get("value"), list) or len(result["value"]) != 1:
        raise _RPCError("getSignatureStatuses")
    status = result["value"][0]
    if status is not None and (not isinstance(status, dict) or "err" not in status):
        raise _RPCError("getSignatureStatuses")
    if status is not None and status["err"] is not None:
        raise TradeError("Transaction was confirmed failed on chain", signature=signature)
    return status


def _confirmed(status):
    return status is not None and status.get("confirmationStatus") in ("confirmed", "finalized")


def _parse_execution(transaction, signature, mint, side, wallet, cfg, expected=None):
    """Actual wallet cost/proceeds, net of all transaction fees (human units)."""
    try:
        meta = transaction["meta"]
        if not isinstance(meta, dict) or "err" not in meta:
            raise ValueError
        if meta["err"] is not None:
            raise TradeError("Transaction was confirmed failed on chain", signature=signature)
        tx = transaction["transaction"]
        if not isinstance(tx["signatures"], list) or len(tx["signatures"]) != 1 or tx["signatures"][0] != signature:
            raise ValueError
        keys = tx["message"]["accountKeys"]
        if not keys or (keys[0].get("pubkey") if isinstance(keys[0], dict) else keys[0]) != str(wallet):
            raise ValueError
        if isinstance(keys[0], dict) and keys[0].get("signer") is not True:
            raise ValueError
        if (not isinstance(meta["preBalances"], list) or not isinstance(meta["postBalances"], list)
                or len(meta["preBalances"]) != len(keys) or len(meta["postBalances"]) != len(keys)):
            raise ValueError
        old_sol, new_sol = meta["preBalances"][0], meta["postBalances"][0]
        if any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in (old_sol, new_sol, meta["fee"])):
            raise ValueError
        balances = []
        for name in ("preTokenBalances", "postTokenBalances"):
            totals = {}
            decimal_map = {}
            indices = set()
            if not isinstance(meta[name], list):
                raise TypeError
            for entry in meta[name]:
                if "owner" not in entry:
                    raise ValueError
                index = entry["accountIndex"]
                if (isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(keys)
                        or index in indices):
                    raise ValueError
                indices.add(index)
                if entry["owner"] != str(wallet):
                    continue
                if entry.get("programId") != TOKEN_PROGRAM:
                    raise ValueError
                info = entry["uiTokenAmount"]
                decimals = info["decimals"]
                amount = info["amount"]
                if (isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 255
                        or not isinstance(amount, str) or not amount.isascii() or not amount.isdigit()):
                    raise ValueError
                token_mint = entry["mint"]
                if token_mint in decimal_map and decimal_map[token_mint] != decimals:
                    raise ValueError
                decimal_map[token_mint] = decimals
                totals[token_mint] = totals.get(token_mint, 0) + int(amount)
            balances.append((totals, decimal_map))
        (pre, pre_dec), (post, post_dec) = balances
        for token_mint in pre:
            if token_mint in post_dec and pre_dec[token_mint] != post_dec[token_mint]:
                raise ValueError
            if token_mint != mint and post.get(token_mint, 0) < pre[token_mint]:
                raise ValueError
        decimals = post_dec.get(mint, pre_dec.get(mint))
        if decimals is None:
            raise ValueError
        raw_delta = post.get(mint, 0) - pre.get(mint, 0)
        quantity = (raw_delta if side == "buy" else -raw_delta) / (10 ** decimals)
        sol_amount = ((old_sol - new_sol) if side == "buy" else (new_sol - old_sol)) / LAMPORTS_PER_SOL
        if quantity <= 0 or sol_amount <= 0 or not math.isfinite(quantity):
            raise ValueError
        if meta["fee"] / LAMPORTS_PER_SOL > cfg.max_fee_sol + 1e-9:
            raise ValueError
        if side == "buy":
            base_budget = float(expected.amount) if expected else cfg.max_trade_sol
            if sol_amount > base_budget * (1 + cfg.slippage_pct / 100) + cfg.max_fee_sol + 1e-9:
                raise ValueError
        elif expected is not None:
            requested_raw = _sale_quantity(expected) * (10 ** decimals)
            if abs(-raw_delta - requested_raw) > 1:
                raise ValueError
        if expected is not None:
            minimum = _economic_minimum(expected, cfg)
            if (quantity if side == "buy" else sol_amount) + 1e-12 < minimum:
                raise ValueError
        price = sol_amount / quantity
        if not math.isfinite(price) or price <= 0:
            raise ValueError
        return TradeResult(signature, "confirmed", side, mint, "live", quantity,
                           sol_amount, price)
    except TradeError as exc:
        if exc.signature == signature and exc.definitively_failed:
            raise
        raise TradePending(signature, "Confirmed transaction violates the expected economic intent") from None
    except (KeyError, TypeError, ValueError, IndexError, OverflowError, AttributeError):
        # Already landed: a parsing/budget anomaly does NOT mean safely failed.
        raise TradePending(signature, "Confirmed transaction needs complete, supported execution metadata") from None


def _execution(signature, mint, side, wallet, cfg, expected=None):
    transaction = _rpc("getTransaction", [signature, {"encoding": "jsonParsed", "commitment": "confirmed",
                                                       "maxSupportedTransactionVersion": 0}], cfg)
    if transaction is None:
        raise TradePending(signature, "Confirmed transaction metadata is not yet available")
    return _parse_execution(transaction, signature, mint, side, wallet, cfg, expected)


def _confirm(signature, blockhash, intent, wallet, cfg):
    timeout = min(_number(cfg.confirmation_timeout, "confirmation timeout"), 300.0)
    interval = min(_number(cfg.confirmation_poll_interval, "confirmation poll interval"), 5.0)
    deadline = time.monotonic() + timeout
    while True:
        try:
            status = _status(signature, cfg)
            if _confirmed(status):
                try:
                    return _execution(signature, intent.mint, intent.side, wallet, cfg, intent)
                except TradePending:
                    pass
            elif status is None:
                valid = _rpc("isBlockhashValid", [str(blockhash), {"commitment": "confirmed"}], cfg)
                if not isinstance(valid, dict) or not isinstance(valid.get("value"), bool):
                    raise _RPCError("isBlockhashValid")
                if not valid["value"]:
                    # Null history is not proof of noninclusion: metadata can lead it.
                    second = _status(signature, cfg)
                    if second is None or _confirmed(second):
                        try:
                            return _execution(signature, intent.mint, intent.side, wallet, cfg, intent)
                        except TradePending:
                            pass
        except _RPCError:
            pass
        if time.monotonic() >= deadline:
            raise TradePending(signature)
        time.sleep(min(interval, max(0, deadline - time.monotonic())))


def sign_and_send_transaction(transaction_bytes, private_key, rpc_url, *, expected=None, on_submit=None):
    """Validate and simulate a bounded intent before signing/broadcasting it.

    The optional-in-signature callback is mandatory in live mode: a durable journal
    is necessary to prevent duplicates after an ambiguous send or process crash.
    """
    cfg, key = _live_settings(private_key)
    if rpc_url != cfg.rpc_url:
        raise TradeError("RPC must match the explicitly configured endpoint")
    intent = _intent(expected, key.pubkey(), cfg)
    if not callable(on_submit):
        raise TradeError("Live trading requires a durable on_submit callback")
    if not isinstance(transaction_bytes, bytes) or not 0 < len(transaction_bytes) <= 1232:
        raise TradeError("Unsupported transaction bytes")
    try:
        tx = VersionedTransaction.from_bytes(transaction_bytes)
    except (BincodeError, ValueError, TypeError):
        raise TradeError("Malformed versioned transaction") from None
    keys = _validate_message(tx, key.pubkey(), intent, cfg)
    addresses, before, decimals = _monitor_accounts(key.pubkey(), intent, cfg, keys)
    snapshot = _validate_writable_accounts(tx, keys, addresses, key.pubkey(), cfg)
    _validate_economic_instructions(tx, keys, snapshot, key.pubkey(), intent, cfg, decimals)
    try:
        signed = VersionedTransaction(tx.message, [key])
        if not all(signed.verify_with_results()):
            raise ValueError
        wire = base64.b64encode(bytes(signed)).decode("ascii")
        signature = str(signed.signatures[0])
    except (SignerError, TransactionError, ValueError, TypeError, IndexError):
        raise TradeError("Unable to sign the validated transaction") from None
    simulated = _rpc("simulateTransaction", [wire, {
        "encoding": "base64", "sigVerify": True, "replaceRecentBlockhash": False,
        "commitment": "confirmed", "innerInstructions": True,
        "accounts": {"encoding": "base64", "addresses": addresses},
    }], cfg)
    if not isinstance(simulated, dict):
        raise TradeError("Invalid simulation response")
    _validate_simulation(simulated.get("value"), keys, addresses, before, key.pubkey(), intent, cfg, decimals)
    _intent(intent, key.pubkey(), cfg)  # Long RPC/simulation work must not outlive the quote.
    try:
        on_submit(signature)
    except Exception:  # noqa: BLE001 - external journal failures must prevent broadcast.
        raise TradeError("Submission journal failed; transaction was not broadcast") from None
    try:
        sent_signature = _rpc("sendTransaction", [wire, {
            "encoding": "base64", "skipPreflight": False, "preflightCommitment": "confirmed", "maxRetries": 0,
        }], cfg)
        if sent_signature != signature:
            raise TradePending(signature, "RPC submission response did not match the local signature")
    except _RPCError as exc:
        if exc.code == -32002:
            raise TradeError("RPC explicitly rejected transaction preflight", signature=signature) from None
        raise TradePending(signature, "Broadcast outcome is uncertain; reconcile the recorded signature") from None
    except TradePending:
        raise
    except Exception:  # noqa: BLE001 - no unexpected post-submission error is safely retryable.
        raise TradePending(signature, "Unexpected broadcast error; reconcile the recorded signature") from None
    try:
        return _confirm(signature, tx.message.recent_blockhash, intent, key.pubkey(), cfg)
    except TradePending:
        raise
    except TradeError as exc:
        if exc.signature == signature and exc.definitively_failed:
            raise
        raise TradePending(signature, "Confirmation needs reconciliation") from None
    except Exception:  # noqa: BLE001 - confirmation crashes must not cause duplicate execution.
        raise TradePending(signature, "Unexpected confirmation error; reconcile the recorded signature") from None


def _paper_trade(token, mint, side, amount, denominated_in_sol, cfg):
    if not isinstance(token, Mapping):
        raise TradeError("Paper mode requires a fresh SOL-denominated token quote")
    price = _number(token.get("price_sol"), "paper SOL/token price")
    observed = _number(token.get("price_observed_at"), "price observation timestamp")
    age = time.time() - observed
    max_age = _number(cfg.quote_max_age, "maximum quote age")
    if age < -1 or age > max_age:
        raise TradeError("Paper price is stale or has an invalid observation timestamp")
    slip = _number(cfg.slippage_pct, "slippage", zero=True)
    if slip >= 100:
        raise TradeError("Unsupported slippage")
    fee = _number(cfg.priority_fee_sol, "paper priority fee", zero=True) + 0.000005
    if fee > cfg.max_fee_sol:
        raise TradeError("Simulated fees exceed the configured fee bound")
    if side == "buy":
        quantity = float(amount) / (price * (1 + slip / 100))
        sol_amount = float(amount) + fee
    else:
        held = _number(token.get("quantity"), "paper token quantity")
        quantity = held * float(amount[:-1]) / 100 if isinstance(amount, str) else float(amount)
        if quantity > held:
            raise TradeError("Paper sell amount exceeds token holdings")
        sol_amount = quantity * price * (1 - slip / 100) - fee
        if sol_amount <= 0:
            raise TradeError("Paper sell proceeds do not cover simulated fees")
    if not math.isfinite(quantity) or quantity <= 0 or not math.isfinite(sol_amount):
        raise TradeError("Unsupported paper fill")
    effective_price = sol_amount / quantity
    if not math.isfinite(effective_price) or effective_price <= 0:
        raise TradeError("Unsupported paper execution price")
    return TradeResult(f"paper-{uuid.uuid4().hex}", "confirmed", side, mint, "paper",
                       quantity, sol_amount, effective_price)


def trade_local(private_key=None, token_mint=None, side="buy", amount_sol=None, *,
                amount=None, denominated_in_sol=None, token=None, on_submit=None):
    """Common adapter. Paper fills use only fresh local ``token`` quote data.

    Buy ``amount_sol``/``amount`` is human SOL; sell ``amount`` is human tokens or
    e.g. ``'100%'`` with ``denominated_in_sol=False``. Results are truthy only once
    confirmed. TradePending must be retained and reconciled, not swallowed.
    """
    cfg = get_settings()
    mint = token_mint or (token.get("mint") or token.get("address") if isinstance(token, Mapping) else None)
    if amount is not None and amount_sol is not None:
        raise TradeError("Specify either amount or amount_sol, not both")
    if denominated_in_sol is None:
        denominated_in_sol = side == "buy"
    if amount is None:
        amount = amount_sol if amount_sol is not None else (cfg.buy_amount_sol if side == "buy" else "100%")
    mint, amount = _trade_parameters(cfg, side, mint, amount, denominated_in_sol)
    if cfg.mode == "paper":
        return _paper_trade(token, mint, side, amount, denominated_in_sol, cfg)
    if cfg.mode != "live":
        raise TradeError("Unsupported trading mode")
    cfg, key = _live_settings(private_key)
    if not callable(on_submit):
        raise TradeError("Live trading requires a durable on_submit callback")
    quote = token if isinstance(token, Mapping) else {}
    intent = _intent(TradeIntent(side, mint, amount, denominated_in_sol, str(key.pubkey()),
                                 quote.get("price_sol"), quote.get("price_observed_at"),
                                 quote.get("quantity")), key.pubkey(), cfg)
    transaction = get_pumpportal_transaction(str(key.pubkey()), side, mint, amount,
                                             denominated_in_sol=denominated_in_sol,
                                             slippage=cfg.slippage_pct, priority_fee=cfg.priority_fee_sol)
    return sign_and_send_transaction(transaction, private_key or cfg.private_key, cfg.rpc_url,
                                      expected=intent, on_submit=on_submit)


def reconcile_trade(signature, mint, side, private_key=None):
    """Return confirmed execution, None if unresolved, or definitive TradeError.

    A signature alone cannot prove blockhash expiry; unresolved historical entries
    remain pending. Restart reconciliation never signs or broadcasts anything.
    """
    cfg, key = _live_settings(private_key)
    _pubkey(mint, "token mint")
    if side not in ("buy", "sell"):
        raise TradeError("Action must be buy or sell")
    try:
        Signature.from_string(signature)
    except (ValueError, TypeError):
        raise TradeError("Invalid transaction signature") from None
    try:
        status = _status(signature, cfg)
        if status is not None and not _confirmed(status):
            return None
        # History can lag even when confirmed transaction metadata is available.
        return _execution(signature, str(mint), side, key.pubkey(), cfg)
    except (TradePending, _RPCError):
        return None
