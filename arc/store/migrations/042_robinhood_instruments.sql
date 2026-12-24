-- 042_robinhood_instruments.sql — OCC symbol <-> Robinhood option instrument UUID (E29.3, D142).
--
-- Robinhood orders and quotes key option contracts by an instrument UUID, Arc by the
-- compact OCC symbol (`arc.structures.occ.format_occ`). One row per contract, written
-- by `arc.data.robinhood.InstrumentMap` on every chain/instrument read and on a cache
-- miss (one `get_option_instruments` call per leg). E29.2 saw no mapping change over
-- the soak, so there is no TTL: `as_of` is the last time Robinhood confirmed the row,
-- and expired contracts simply stop being asked for. A different UUID for the same OCC
-- replaces the row (the UUID is unique, so the old pairing is dropped).
--
-- Market reference data only: no account number, position or order lives here.
CREATE TABLE IF NOT EXISTS robinhood_instruments (
    occ_symbol       TEXT PRIMARY KEY,           -- compact OCC, e.g. AAPL270115C00337500
    instrument_id    TEXT NOT NULL UNIQUE,       -- Robinhood option instrument UUID
    chain_id         TEXT NOT NULL,              -- Robinhood option chain UUID
    chain_symbol     TEXT NOT NULL,
    expiration       TEXT NOT NULL,              -- YYYY-MM-DD
    strike           TEXT NOT NULL,              -- Robinhood's strike string ("337.5000")
    option_type      TEXT NOT NULL CHECK (option_type IN ('call', 'put')),
    min_ticks_json   TEXT,                       -- {"above_tick","below_tick","cutoff_price"}
    sellout_datetime TEXT,                       -- RH force-close time (ISO 8601)
    tradability      TEXT,
    state            TEXT,
    as_of            TEXT NOT NULL               -- ISO datetime (ET) of the last confirmation
);
