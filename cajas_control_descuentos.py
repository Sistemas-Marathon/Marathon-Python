# cajas_control_descuentos.py
"""Control de descuentos (Cajas). Portado desde el script standalone
ControlDescuentos (generar_informe.py), manteniendo la misma logica de
relacion/ambiguedad y conciliacion de pagos ya validada contra Cegid
(01/12/2026: 379/379 filas, 232/232 documentos)."""
import streamlit as st
import pandas as pd
import pymssql
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO


def norm(value) -> str:
    return "" if value is None else str(value).strip().upper()


def decimal_value(value) -> Decimal:
    if value is None or value == "":
        return Decimal("0.00")
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_ar(value: Decimal) -> str:
    value = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    negative = value < 0
    value = abs(value)
    rendered = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if rendered.endswith(",00"):
        rendered = rendered[:-3]
    return ("-" if negative else "") + "$" + rendered


DISCOUNTS_SQL = """
SELECT
    d.MLR_NATUREPIECEG, d.MLR_SOUCHE, d.MLR_NUMERO, d.MLR_INDICEG,
    d.MLR_NUMLIGNE, d.MLR_NUMORDRE, d.MLR_RANG, d.MLR_DATEPIECE,
    d.MLR_TYPEREMISE, d.MLR_REMISE, d.MLR_TOTALBASEDEV,
    d.MLR_MONTANTTTCDEV,
    p.p_match_count, p.GP_CAISSE, p.GP_ETABLISSEMENT, p.GP_TIERS,
    p.GP_TOTALTTC,
    l.l_match_count, l.GL_CODEARTICLE, l.GL_ARTICLE, l.GL_TARIFTIERS,
    l.GL_CAISSE, l.GL_TOTALTTC, l.GL_TIERS,
    a.a_match_count, a.GA_LIBELLE,
    t.t_match_count, t.T_LIBELLE, t.T_PRENOM
FROM dbo.LIGNEREMISE AS d
OUTER APPLY (
    SELECT COUNT_BIG(*) AS p_match_count,
           MIN(x.GP_CAISSE) AS GP_CAISSE,
           MIN(x.GP_ETABLISSEMENT) AS GP_ETABLISSEMENT,
           MIN(x.GP_TIERS) AS GP_TIERS,
           MIN(x.GP_TOTALTTC) AS GP_TOTALTTC
    FROM dbo.PIECE AS x
    WHERE x.GP_NATUREPIECEG = d.MLR_NATUREPIECEG
      AND x.GP_SOUCHE = d.MLR_SOUCHE
      AND x.GP_NUMERO = d.MLR_NUMERO
      AND x.GP_INDICEG = d.MLR_INDICEG
      AND x.GP_DATEPIECE = d.MLR_DATEPIECE
) AS p
OUTER APPLY (
    SELECT COUNT_BIG(*) AS l_match_count,
           MIN(x.GL_CODEARTICLE) AS GL_CODEARTICLE,
           MIN(x.GL_ARTICLE) AS GL_ARTICLE,
           MIN(x.GL_TARIFTIERS) AS GL_TARIFTIERS,
           MIN(x.GL_CAISSE) AS GL_CAISSE,
           MIN(x.GL_TOTALTTC) AS GL_TOTALTTC,
           MIN(x.GL_TIERS) AS GL_TIERS
    FROM dbo.LIGNE AS x
    WHERE x.GL_NATUREPIECEG = d.MLR_NATUREPIECEG
      AND x.GL_SOUCHE = d.MLR_SOUCHE
      AND x.GL_NUMERO = d.MLR_NUMERO
      AND x.GL_INDICEG = d.MLR_INDICEG
      AND x.GL_DATEPIECE = d.MLR_DATEPIECE
      AND x.GL_NUMLIGNE = d.MLR_NUMLIGNE
) AS l
OUTER APPLY (
    SELECT COUNT_BIG(*) AS a_match_count, MIN(x.GA_LIBELLE) AS GA_LIBELLE
    FROM dbo.ARTICLE AS x
    WHERE x.GA_ARTICLE = l.GL_ARTICLE
) AS a
OUTER APPLY (
    SELECT COUNT_BIG(*) AS t_match_count,
           MIN(x.T_LIBELLE) AS T_LIBELLE,
           MIN(x.T_PRENOM) AS T_PRENOM
    FROM dbo.TIERS AS x
    WHERE x.T_TIERS = p.GP_TIERS
) AS t
WHERE d.MLR_DATEPIECE >= %s
  AND d.MLR_DATEPIECE < DATEADD(day, 1, %s)
ORDER BY p.GP_CAISSE, p.GP_TIERS, d.MLR_DATEPIECE, d.MLR_NUMERO,
         d.MLR_NUMLIGNE, d.MLR_NUMORDRE, d.MLR_RANG
"""

PAYMENTS_SQL = """
WITH DiscountTickets AS (
    SELECT DISTINCT p.GP_NATUREPIECEG, p.GP_SOUCHE, p.GP_NUMERO,
           p.GP_INDICEG, p.GP_DATEPIECE, p.GP_TOTALTTC
    FROM dbo.PIECE AS p
    JOIN dbo.LIGNEREMISE AS d
      ON d.MLR_NATUREPIECEG = p.GP_NATUREPIECEG
     AND d.MLR_SOUCHE = p.GP_SOUCHE
     AND d.MLR_NUMERO = p.GP_NUMERO
     AND d.MLR_INDICEG = p.GP_INDICEG
     AND d.MLR_DATEPIECE = p.GP_DATEPIECE
    WHERE p.GP_DATEPIECE >= %s
      AND p.GP_DATEPIECE < DATEADD(day, 1, %s)
)
SELECT t.GP_NATUREPIECEG, t.GP_SOUCHE, t.GP_NUMERO,
       t.GP_INDICEG, t.GP_DATEPIECE, t.GP_TOTALTTC,
    e.GPE_NUMECHE, e.GPE_MODEPAIE, e.GPE_MONTANTECHE,
       m.m_match_count, m.MP_LIBELLE
FROM DiscountTickets AS t
LEFT JOIN dbo.PIEDECHE AS e
  ON e.GPE_NATUREPIECEG = t.GP_NATUREPIECEG
 AND e.GPE_SOUCHE = t.GP_SOUCHE
 AND e.GPE_NUMERO = t.GP_NUMERO
 AND e.GPE_INDICEG = t.GP_INDICEG
 AND e.GPE_DATEPIECE = t.GP_DATEPIECE
OUTER APPLY (
    SELECT COUNT_BIG(*) AS m_match_count, MIN(x.MP_LIBELLE) AS MP_LIBELLE
    FROM dbo.MODEPAIE AS x
    WHERE x.MP_MODEPAIE = e.GPE_MODEPAIE
) AS m
ORDER BY t.GP_DATEPIECE, t.GP_NATUREPIECEG, t.GP_SOUCHE,
         t.GP_NUMERO, t.GP_INDICEG, e.GPE_NUMECHE
"""


def fetch_dicts(cursor):
    return [dict(zip([c[0] for c in cursor.description], row)) for row in cursor.fetchall()]


def payment_ticket_key(row):
    value = row["GP_DATEPIECE"]
    return (
        norm(row["GP_NATUREPIECEG"]), norm(row["GP_SOUCHE"]),
        int(row["GP_NUMERO"]), int(row["GP_INDICEG"] or 0),
        value.date() if hasattr(value, "date") else value,
    )


def discount_ticket_key(row):
    if row["p_match_count"] != 1:
        return None
    value = row["MLR_DATEPIECE"]
    return (
        norm(row["MLR_NATUREPIECEG"]), norm(row["MLR_SOUCHE"]),
        int(row["MLR_NUMERO"]), int(row["MLR_INDICEG"] or 0),
        value.date() if hasattr(value, "date") else value,
    )


def row_identity(row):
    return (
        norm(row["MLR_NATUREPIECEG"]), norm(row["MLR_SOUCHE"]),
        int(row["MLR_NUMERO"]), int(row["MLR_INDICEG"] or 0),
        int(row["MLR_NUMLIGNE"]), int(row["MLR_NUMORDRE"] or 0),
        int(row["MLR_RANG"] or 0), norm(row["MLR_TYPEREMISE"]),
    )


def build_payments(rows, incidents):
    per_ticket = defaultdict(list)
    totals = {}
    for row in rows:
        key = payment_ticket_key(row)
        totals[key] = decimal_value(row["GP_TOTALTTC"])
        if row["GPE_NUMECHE"] is not None or row["GPE_MODEPAIE"] is not None or row["GPE_MONTANTECHE"] is not None:
            per_ticket[key].append(row)

    result = {}
    stats = {"tickets": len(totals), "sum_ok": 0, "missing": 0, "combined": 0}
    for key, total in totals.items():
        payments = per_ticket.get(key, [])
        if not payments:
            result[key] = {"text": "SIN COINCIDENCIA DE PAGO", "total": total,
                           "paid": Decimal("0.00"), "has_payments": False, "method_count": 0}
            stats["missing"] += 1
            incidents.append(f"SIN COINCIDENCIA DE PAGO | {key}")
            continue

        grouped = defaultdict(Decimal)
        labels_by_code = defaultdict(set)
        ambiguous = False
        for row in payments:
            code = norm(row["GPE_MODEPAIE"])
            label = (row["MP_LIBELLE"] or "").strip()
            if row["m_match_count"] != 1:
                ambiguous = True
                incidents.append(f"MEDIO DE PAGO AMBIGUO | {key} | código={code}")
            labels_by_code[code].add(label)
            grouped[(code, label)] += decimal_value(row["GPE_MONTANTECHE"])

        if any(len(labels) > 1 for labels in labels_by_code.values()):
            ambiguous = True

        total_paid = sum(grouped.values(), Decimal("0.00"))
        if total_paid == total:
            stats["sum_ok"] += 1
        else:
            incidents.append(f"DIFERENCIA DE COBRO | {key} | ticket={total} | cobros={total_paid}")

        method_count = len({code for code, _ in grouped})
        if method_count > 1:
            stats["combined"] += 1
        parts = []
        for (code, label), amount in sorted(grouped.items(), key=lambda item: (item[0][1].casefold(), item[0][0])):
            parts.append(f"{label or code or 'MEDIO SIN CÓDIGO'} ({money_ar(amount)})")
        text = " + ".join(parts)
        if ambiguous:
            text += " [RELACIÓN AMBIGUA]"
        if total_paid != total:
            text += f" [DIFERENCIA VS TICKET: {money_ar(total - total_paid)}]"
        result[key] = {"text": text, "total": total, "paid": total_paid,
                       "has_payments": True, "method_count": method_count}
    return result, stats


def make_output_rows(discounts, payments, incidents):
    identity_counts = Counter(row_identity(row) for row in discounts)
    rows = []
    for record in discounts:
        key = row_identity(record)
        p_count = int(record["p_match_count"] or 0)
        l_count = int(record["l_match_count"] or 0)
        a_count = int(record["a_match_count"] or 0)
        t_count = int(record["t_match_count"] or 0)

        line_cash = str(record["GL_CAISSE"]).strip() if l_count == 1 and record["GL_CAISSE"] is not None else ""
        header_cash = str(record["GP_CAISSE"]).strip() if p_count == 1 and record["GP_CAISSE"] is not None else ""
        cash = line_cash or header_cash
        if not cash:
            incidents.append(f"EXCLUIDO DEL INFORME: DOCUMENTO SIN CAJA | {key}")
            continue

        status = []
        for label, count in [("CABECERA", p_count), ("LÍNEA", l_count), ("ARTÍCULO", a_count), ("CLIENTE", t_count)]:
            if count == 0:
                status.append(f"SIN COINCIDENCIA {label}")
            elif count > 1:
                status.append(f"RELACIÓN AMBIGUA {label}")

        ticket_key = discount_ticket_key(record)
        if ticket_key is None:
            form = "SIN COINCIDENCIA DE CABECERA"
        else:
            payment_info = payments.get(ticket_key)
            form = payment_info["text"] if payment_info else "SIN COINCIDENCIA DE PAGO"
        if status:
            form = f"{form} [{'; '.join(status)}]"

        surname = record["T_LIBELLE"] if t_count == 1 else None
        first_name = record["T_PRENOM"] if t_count == 1 else None
        tariff = record["GL_TARIFTIERS"] if l_count == 1 else None
        article_code = record["GL_CODEARTICLE"] if l_count == 1 else None
        article_name = record["GA_LIBELLE"] if (l_count == 1 and a_count == 1) else None
        establishment = record["GP_ETABLISSEMENT"] if p_count == 1 else None
        invoiced = record["GL_TOTALTTC"] if l_count == 1 else None

        rows.append({
            "Razón social / nombre": surname,
            "Nombre": first_name,
            "Caja de la línea": cash,
            "Fecha del documento": record["MLR_DATEPIECE"],
            "Número del documento": int(record["MLR_NUMERO"]),
            "Tarifa terceros": tariff,
            "Porcentaje de descuento": float(decimal_value(record["MLR_REMISE"])),
            "Tipo de descuento": record["MLR_TYPEREMISE"],
            "Código artículo línea": article_code,
            "Nombre artículo": article_name,
            "Base del descuento en divisa": float(decimal_value(record["MLR_TOTALBASEDEV"])),
            "Importe del ingreso en divisa (impuestos incluidos)": float(decimal_value(record["MLR_MONTANTTTCDEV"])),
            "importe facturado": float(decimal_value(invoiced)) if invoiced is not None else None,
            "SUC": establishment,
            "Forma de pago": form,
        })
    return rows


def run():
    st.title("🏷️ Control de Descuentos (Cajas)")
    st.caption(
        "Portado del informe standalone ya validado contra Cegid "
        "(01/12/2026: 379/379 filas, 232/232 documentos). Descuentos de "
        "LIGNEREMISE, relacionados a LIGNE/PIECE/ARTICLE/TIERS; forma de "
        "pago conciliada desde PIEDECHE sin multiplicar filas. SUC se "
        "completa siempre desde PIECE.GP_ETABLISSEMENT."
    )

    fecha_inicio = st.date_input("📅 Fecha de inicio")
    fecha_fin = st.date_input("📅 Fecha de fin")

    if st.button("📥 Consultar y descargar"):
        try:
            conn = pymssql.connect(
                server=st.secrets["DB_SERVER"],
                port=int(st.secrets["DB_PORT"]),
                user=st.secrets["DB_USER"],
                password=st.secrets["DB_PASSWORD"],
                database=st.secrets["DB_NAME"],
            )
            cursor = conn.cursor()
            cursor.execute(DISCOUNTS_SQL, (fecha_inicio, fecha_fin))
            discounts = fetch_dicts(cursor)
            cursor.execute(PAYMENTS_SQL, (fecha_inicio, fecha_fin))
            payment_rows = fetch_dicts(cursor)
            conn.close()

            incidents = []
            payments, _ = build_payments(payment_rows, incidents)
            output_rows = make_output_rows(discounts, payments, incidents)
            df = pd.DataFrame(output_rows)

            st.success(f"✅ Consulta exitosa: {len(df)} filas ({len(discounts)} líneas de descuento fuente)")
            if incidents:
                with st.expander(f"⚠️ {len(incidents)} incidencias de relación/pago"):
                    st.text("\n".join(incidents))
            st.dataframe(df)

            output = BytesIO()
            df.to_excel(output, index=False)
            st.download_button(
                "📄 Descargar Excel",
                output.getvalue(),
                file_name="control_descuentos.xlsx",
            )

        except Exception as e:
            st.error(f"❌ Error: {e}")
