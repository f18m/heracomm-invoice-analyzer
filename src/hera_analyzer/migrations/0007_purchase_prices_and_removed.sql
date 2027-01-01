-- What was paid to buy the energy, gas or water itself, and the documents `hera check --fix` removed.

-- Per billed period, the cost of the commodity alone (no transport, system charges, fixed
-- network fees or taxes) and the quantity it was charged on; their ratio is the purchase price.
-- Average it over several bills as SUM(bought_eur) / SUM(bought_quantity).
--   2026 layout (electricity, gas): "di cui spesa per la vendita" of "Quota per consumi".
--   Legacy layout: "Spesa per la materia energia/gas", less the estimates already charged
--     ("Acconti spesa per la materia"), as the billed quantity is net of them too. That line
--     can hold a monthly fee of the supplier, which these bills do not print apart.
--   Water: "quota acquedotto", charged on the volume before the previous estimate is taken off.
-- bought_eur is NULL when the bill's line was not read. Cancelled and duplicate periods are left out.
CREATE VIEW v_purchase_prices AS
SELECT b.*,
       CASE WHEN b.bought_quantity > 0 THEN b.bought_eur / b.bought_quantity END AS price_eur
FROM (SELECT p.period_id,
             p.supply_id,
             p.supply_code,
             p.supply_name,
             p.utility,
             p.period_start,
             p.period_end,
             p.days,
             p.issue_date,
             p.unit,
             CASE WHEN p.utility = 'water' THEN MAX(CASE WHEN v.name = 'quota_acquedotto_eur' THEN v.value END)
                  WHEN p.layout = 'hera_2026' THEN MAX(CASE WHEN v.name = 'vendita_eur' THEN v.value END)
                  ELSE MAX(CASE WHEN v.name IN ('materia_energia_eur', 'materia_gas_eur') THEN v.value END)
                       + TOTAL(CASE WHEN v.name = 'acconti_materia_eur' THEN v.value END)
             END AS bought_eur,
             CASE WHEN p.utility = 'water' THEN SUM(CASE WHEN v.name IN ('rilevato_mc', 'stimato_mc') THEN v.value END)
                  ELSE p.quantity
             END AS bought_quantity
      FROM v_periods p
      LEFT JOIN period_values v ON v.period_id = p.period_id
      WHERE p.kind = 'usage'
        AND p.period_id NOT IN (SELECT period_id FROM v_duplicate_periods)
        AND p.period_id NOT IN (SELECT period_id FROM v_cancelled_periods)
      GROUP BY p.period_id) b;

-- Copies of a bill removed by `hera check --fix`. An import that meets the same file again (it
-- may still be in the inbox folder) takes it as already imported, as kept_document_id.
CREATE TABLE removed_documents (
    sha256           TEXT    PRIMARY KEY,
    original_name    TEXT    NOT NULL,
    removed_at       TEXT    NOT NULL,
    -- the copy that stayed; once that is gone too, the removed file can be imported again
    kept_document_id INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE
);
