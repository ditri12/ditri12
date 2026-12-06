/*
  Daily sales export from SAP Business One (SQL Server)
  One row per: date x sales employee x customer
  Range: from @FromDate up to today (the PowerShell script sets @FromDate)

  Amount = net before VAT, in local currency, after line and document discounts.
  Calculated from the document lines, so freight is excluded and invoices that
  deduct a down payment are still counted at their full value.
  Credit memos are subtracted. Cancelled documents and cancellation documents are excluded.
  Sales employee = the one on the document (not the one on the customer card).
*/
SET NOCOUNT ON;

SELECT
    CONVERT(char(10), X.DocDate, 23)          AS SaleDate,
    X.SlpCode                                 AS SalesEmployeeCode,
    ISNULL(S.SlpName, N'')                    AS SalesEmployeeName,
    X.CardCode                                AS CustomerCode,
    X.CardName                                AS CustomerName,
    SUM(CASE WHEN X.DocKind = 'INV' THEN 1 ELSE 0 END)           AS InvoiceCount,
    SUM(CASE WHEN X.DocKind = 'CRN' THEN 1 ELSE 0 END)           AS CreditMemoCount,
    CAST(SUM(CASE WHEN X.DocKind = 'INV' THEN X.NetAmount ELSE 0 END) AS decimal(19,2)) AS InvoiceAmount,
    CAST(SUM(CASE WHEN X.DocKind = 'CRN' THEN X.NetAmount ELSE 0 END) AS decimal(19,2)) AS CreditAmount,
    CAST(SUM(CASE WHEN X.DocKind = 'INV' THEN X.NetAmount ELSE -X.NetAmount END) AS decimal(19,2)) AS NetSales
FROM (
    SELECT 'INV' AS DocKind, H.DocDate, H.SlpCode, H.CardCode, H.CardName,
           L.LinesNet * (1 - ISNULL(H.DiscPrcnt, 0) / 100.0) AS NetAmount
    FROM OINV H
    CROSS APPLY (SELECT ISNULL(SUM(R.LineTotal), 0) AS LinesNet
                 FROM INV1 R WHERE R.DocEntry = H.DocEntry) L
    WHERE H.CANCELED = 'N'
      AND H.DocDate >= @FromDate
      AND H.DocDate <  DATEADD(DAY, 1, CAST(GETDATE() AS date))

    UNION ALL

    SELECT 'CRN', H.DocDate, H.SlpCode, H.CardCode, H.CardName,
           L.LinesNet * (1 - ISNULL(H.DiscPrcnt, 0) / 100.0)
    FROM ORIN H
    CROSS APPLY (SELECT ISNULL(SUM(R.LineTotal), 0) AS LinesNet
                 FROM RIN1 R WHERE R.DocEntry = H.DocEntry) L
    WHERE H.CANCELED = 'N'
      AND H.DocDate >= @FromDate
      AND H.DocDate <  DATEADD(DAY, 1, CAST(GETDATE() AS date))
) X
LEFT JOIN OSLP S ON S.SlpCode = X.SlpCode
GROUP BY X.DocDate, X.SlpCode, S.SlpName, X.CardCode, X.CardName
ORDER BY X.DocDate, X.SlpCode, X.CardCode;
