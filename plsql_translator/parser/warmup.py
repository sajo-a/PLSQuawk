"""Warm the parser up before the first real conversion.

The ANTLR runtime builds its prediction tables the first time it meets each kind of
construct, which makes the first conversion in a process slow (18 s for a 270-line
block on the reference machine; 0.15 s the second time). The GUI parses this sample
in the background at start, while the user is still reading or pasting.

The sample is synthetic, written for this purpose, and covers the constructs real
code uses most. Its results are thrown away.
"""

from __future__ import annotations

SAMPLE = """
CREATE OR REPLACE PACKAGE BODY warm_pkg AS
  g_count PLS_INTEGER := 0;

  FUNCTION f_rate(p_code IN VARCHAR2, p_day IN DATE DEFAULT SYSDATE) RETURN NUMBER IS
    v_rate NUMBER(12,4);
  BEGIN
    SELECT NVL(MAX(r.rate), 0) INTO v_rate
      FROM rates r
     WHERE r.code = UPPER(TRIM(p_code))
       AND r.valid_from <= TRUNC(p_day)
       AND (r.valid_to IS NULL OR r.valid_to > TRUNC(p_day, 'MM'));
    RETURN ROUND(GREATEST(LEAST(v_rate, 100), 0), 2);
  EXCEPTION
    WHEN NO_DATA_FOUND THEN RETURN NULL;
    WHEN TOO_MANY_ROWS THEN RAISE_APPLICATION_ERROR(-20010, 'Too many rates for ' || p_code);
  END f_rate;

  PROCEDURE p_run(p_month IN DATE, p_mode IN VARCHAR2 := 'FULL', p_out OUT NUMBER) IS
    TYPE t_ids IS TABLE OF NUMBER INDEX BY PLS_INTEGER;
    v_ids    t_ids;
    v_total  NUMBER := 0;
    v_flag   BOOLEAN := FALSE;
    e_bad    EXCEPTION;
    PRAGMA EXCEPTION_INIT(e_bad, -20099);
    CURSOR c_main(cp_status VARCHAR2) IS
      SELECT a.id, a.name, NVL(b.qty, 0) AS qty, COUNT(DISTINCT c.ref_id) AS refs,
             CASE WHEN a.kind = 'X' THEN 'EXTRA' WHEN a.kind IN ('Y', 'Z') THEN 'OTHER' ELSE 'NONE' END AS kind_txt
        FROM accounts a
        LEFT JOIN (SELECT acc_id, SUM(qty) AS qty
                     FROM movements
                    WHERE move_date >= TRUNC(p_month, 'MM')
                      AND move_date < ADD_MONTHS(TRUNC(p_month, 'MM'), 1)
                    GROUP BY acc_id
                   HAVING SUM(qty) > 0) b ON b.acc_id = a.id
        JOIN refs c ON c.acc_id = a.id AND c.status = cp_status
       WHERE a.active = 'Y'
         AND EXISTS (SELECT 1 FROM owners o WHERE o.acc_id = a.id)
         AND a.id NOT IN (SELECT x.acc_id FROM excluded x)
       GROUP BY a.id, a.name, b.qty, a.kind
       ORDER BY a.id DESC;
  BEGIN
    IF p_month IS NULL OR p_mode NOT IN ('FULL', 'DELTA') THEN
      RAISE e_bad;
    ELSIF p_mode = 'DELTA' AND g_count > 10 THEN
      v_flag := TRUE;
    ELSE
      NULL;
    END IF;
    FOR r IN c_main('OPEN') LOOP
      v_total := v_total + ROUND(r.qty * f_rate(r.kind_txt) / 100, 2);
      CASE r.kind_txt
        WHEN 'EXTRA' THEN v_total := v_total + 1;
        ELSE v_total := v_total - 1;
      END CASE;
      MERGE INTO totals t
      USING (SELECT r.id AS id, TRUNC(p_month, 'MM') AS month, v_total AS amount FROM dual) s
         ON (t.id = s.id AND t.month = s.month)
       WHEN MATCHED THEN UPDATE SET t.amount = s.amount, t.updated_on = SYSDATE
       WHEN NOT MATCHED THEN INSERT (id, month, amount, created_on) VALUES (s.id, s.month, s.amount, SYSDATE);
      g_count := g_count + 1;
      DBMS_OUTPUT.PUT_LINE('Account ' || r.name || ': ' || TO_CHAR(v_total, '999G990D00'));
    END LOOP;
    SELECT id BULK COLLECT INTO v_ids FROM accounts WHERE active = 'N';
    FORALL i IN 1 .. v_ids.COUNT
      DELETE FROM totals WHERE id = v_ids(i);
    UPDATE accounts SET last_run = SYSDATE, run_count = run_count + 1 WHERE id IN (SELECT id FROM totals);
    INSERT INTO run_log (run_id, run_date, mode_code, total)
    SELECT run_seq.NEXTVAL, SYSDATE, p_mode, SUM(amount) FROM totals WHERE month = TRUNC(p_month, 'MM');
    WHILE v_total > 1000 LOOP
      v_total := v_total / 2;
      EXIT WHEN v_total < 10;
    END LOOP;
    p_out := v_total;
    COMMIT;
  EXCEPTION
    WHEN e_bad THEN
      ROLLBACK;
      RAISE_APPLICATION_ERROR(-20001, 'Invalid month or mode');
    WHEN OTHERS THEN
      ROLLBACK;
      DBMS_OUTPUT.PUT_LINE('Failed: ' || SQLERRM);
      RAISE;
  END p_run;
END warm_pkg;
/
DECLARE
  v_day  DATE := DATE '2026-01-31';
  v_out  NUMBER;
BEGIN
  warm_pkg.p_run(v_day, p_out => v_out);
  IF v_out BETWEEN 1 AND 10 AND v_day LIKE '%31%' THEN
    EXECUTE IMMEDIATE 'BEGIN NULL; END;';
  END IF;
END;
/
DECLARE
    v_period        DATE := DATE '2025-03-01';
    v_days          NUMBER := 20;
    v_pct           NUMBER(5,2);
    v_part_a        NUMBER(5,2);
    v_part_b        NUMBER(5,2);
    v_amount        NUMBER(12,2);
    v_rows          PLS_INTEGER := 0;
    CURSOR c_people IS
        SELECT
            p.person_id,
            p.person_name,
            p.base_pay,
            NVL(v.visit_days, 0) AS visit_days,
            NVL(w.work_hours, 0) AS work_hours,
            NVL(t.trained, 0) AS trained
        FROM people p
        LEFT JOIN (
            SELECT person_id, COUNT(DISTINCT TRUNC(visit_date)) AS visit_days
            FROM person_visits
            WHERE visit_type = 'SITE'
              AND visit_date >= TRUNC(v_period, 'MM')
              AND visit_date < ADD_MONTHS(
                    TRUNC(v_period, 'MM'), 1
                  )
            GROUP BY person_id
        ) v ON v.person_id = p.person_id
        LEFT JOIN (
            SELECT person_id, SUM(work_hours) AS work_hours
            FROM person_hours
            WHERE work_date >= TRUNC(v_period, 'MM')
            GROUP BY person_id
        ) w ON w.person_id = p.person_id
        LEFT JOIN (
            SELECT trainer_id, COUNT(DISTINCT trainee_id) AS trained
            FROM person_training
            GROUP BY trainer_id
        ) t ON t.trainer_id = p.person_id
        WHERE p.active_flag = 'Y'
        ORDER BY p.person_id;
BEGIN
    IF v_days <= 0 THEN
        RAISE_APPLICATION_ERROR(
            -20002,
            'Days must be positive.'
        );
    END IF;
    DBMS_OUTPUT.PUT_LINE(
        'Starting for ' ||
        TO_CHAR(v_period, 'MON-YYYY')
    );
    FOR rec IN c_people LOOP
        v_pct :=
            ROUND(
                LEAST(
                    rec.visit_days / v_days * 100,
                    100
                ),
                2
            );
        IF v_pct >= 95 THEN
            v_part_a := 5;
        ELSIF v_pct >= 80 THEN
            v_part_a := 2;
        ELSE
            v_part_a := 0;
        END IF;
        v_part_b := LEAST(rec.trained * 2, 6);
        v_amount := ROUND(rec.base_pay * (v_part_a + v_part_b) / 100, 2);
        MERGE INTO person_payout tgt
        USING (
            SELECT
                rec.person_id AS person_id,
                TRUNC(v_period, 'MM') AS period,
                v_amount AS amount
            FROM dual
        ) src
        ON (
            tgt.person_id = src.person_id
            AND tgt.period = src.period
        )
        WHEN MATCHED THEN
            UPDATE SET
                tgt.amount = src.amount,
                tgt.updated_on = SYSDATE
        WHEN NOT MATCHED THEN
            INSERT (
                person_id,
                period,
                amount,
                created_on
            )
            VALUES (
                src.person_id,
                src.period,
                src.amount,
                SYSDATE
            );
        v_rows := v_rows + 1;
        DBMS_OUTPUT.PUT_LINE(
            'Person: ' || rec.person_name ||
            ' | Visits: ' || v_pct ||
            '% | Amount: ' || v_amount
        );
    END LOOP;
    COMMIT;
EXCEPTION
    WHEN OTHERS THEN
        ROLLBACK;
        DBMS_OUTPUT.PUT_LINE(
            'Failed: ' || SQLERRM
        );
        RAISE;
END;
/
CREATE OR REPLACE TRIGGER trg_warm BEFORE INSERT OR UPDATE ON accounts FOR EACH ROW
BEGIN
  IF :NEW.status <> :OLD.status THEN
    :NEW.changed_on := SYSDATE;
  END IF;
END;
/
"""


def warm_up() -> float:
    """Parse the sample; returns the seconds it took. Never raises."""
    import time

    from ..pipeline import analyse_bytes

    started = time.perf_counter()
    try:
        analyse_bytes("warmup.sql", SAMPLE.encode("utf-8"), None)
    except Exception:  # noqa: BLE001 - warming up is only an optimisation
        pass
    return time.perf_counter() - started
