# ייצוא מכירות יומי מ-SAP Business One למערכת הסוכנים

סקריפט שרץ כל יום (או כל שעה) על שרת Windows. הוא מושך את המכירות מ-SAP B1 וכותב קובץ CSV
לתיקייה שמערכת הסוכנים קוראת ממנה. הסקריפט **רק קורא** נתונים ולא משנה כלום ב-SAP.

## הקבצים

| קובץ | מה הוא עושה |
|---|---|
| `sales_daily.sql` | השאילתה: מכירות נטו לפי יום × סוכן × לקוח |
| `Export-SalesDaily.ps1` | מריץ את השאילתה וכותב את קובץ ה-CSV |

## מה יוצא בקובץ

`sales_daily.csv`: שורה לכל **תאריך × סוכן × לקוח**, מ-1 בינואר של השנה הנוכחית ועד היום.
הקובץ נבנה מחדש מלא בכל ריצה, כך שגם תיקון של מסמך ישן מתעדכן.

| עמודה | תוכן |
|---|---|
| `SaleDate` | תאריך המסמך (yyyy-MM-dd) |
| `SalesEmployeeCode` / `SalesEmployeeName` | הסוכן **שעל המסמך** |
| `CustomerCode` / `CustomerName` | הלקוח |
| `InvoiceCount` / `CreditMemoCount` | מספר חשבוניות / זיכויים |
| `InvoiceAmount` / `CreditAmount` | סכום חשבוניות / זיכויים |
| `NetSales` | חשבוניות פחות זיכויים. **זה המספר ליעדים** |

- הסכומים הם **לפני מע"מ**, במטבע המקומי, אחרי הנחות שורה ומסמך, ובלי הובלה.
- חשבונית שקוזזה ממנה מקדמה נספרת בערכה המלא.
- מסמכים מבוטלים לא נכללים.
- גם חשבוניות שיריון נכללות.
- פורמט הקובץ: UTF-8, מופרד בפסיקים, כל שדה במירכאות, ונקודה עשרונית.

## התקנה (פעם אחת, על שרת ה-SAP או שרת בתוך הרשת)

1. מעתיקים את שני הקבצים לתיקייה בשרת, למשל `C:\Scripts\SalesExport\`.
2. **הרשאות:** משתמש Windows שיריץ את המשימה צריך הרשאת **קריאה בלבד** (`db_datareader`)
   על מסד הנתונים של החברה, והרשאת כתיבה לתיקיית היעד.
   מומלץ משתמש ייעודי ולא `sa` ולא משתמש של אדם.
3. **בדיקה ידנית** ב-PowerShell:
   ```powershell
   cd C:\Scripts\SalesExport
   .\Export-SalesDaily.ps1 -SqlServer "SAPSRV" -Database "SBO_MYCOMPANY" -OutputFolder "\\FILESRV\SalesExport"
   ```
   את שם השרת ושם מסד הנתונים (מתחיל בדרך כלל ב-`SBO_`) רואים במסך הכניסה ל-SAP ← "בחר חברה".
   אם PowerShell חוסם הרצה: `Set-ExecutionPolicy -Scope Process Bypass`.
4. **תזמון יומי** (CMD כמנהל):
   ```bat
   schtasks /Create /TN "SAP Sales Daily Export" /SC DAILY /ST 23:30 /RU "DOMAIN\svc_salesexport" /RP * ^
     /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\Scripts\SalesExport\Export-SalesDaily.ps1 -SqlServer SAPSRV -Database SBO_MYCOMPANY -OutputFolder \\FILESRV\SalesExport"
   ```
   לעדכון כל שעה בשעות העבודה במקום פעם ביום, מחליפים את `/SC DAILY /ST 23:30`
   ב-`/SC HOURLY /ST 07:00 /DU 13:00`.

## אפשרויות

| פרמטר | ברירת מחדל | הסבר |
|---|---|---|
| `-FromDate` | 1 בינואר השנה | מאיזה תאריך לייצא, למשל `-FromDate 2026-01-01` |
| `-Delimiter` | `,` | למשל `";"` אם המערכת מצפה לנקודה-פסיק |
| `-Utf8Bom` | כבוי | מוסיף BOM, כדי שאקסל יציג עברית כשפותחים את הקובץ ישירות |
| `-KeepArchiveDays` | 30 | כמה ימים לשמור עותקים בתיקיית `archive` |
| `-SqlUser` + `-SqlPasswordFile` | — | התחברות עם משתמש SQL במקום Windows |

**משתמש SQL:** לא שומרים סיסמה בטקסט. יוצרים קובץ סיסמה מוצפן, **מחובר כמשתמש שמריץ את המשימה**:
```powershell
Read-Host "SQL password" -AsSecureString | ConvertFrom-SecureString | Set-Content C:\Scripts\SalesExport\sql.pwd
```
ואז מוסיפים `-SqlUser report_reader -SqlPasswordFile C:\Scripts\SalesExport\sql.pwd`.

## אחרי כל ריצה

- `sales_daily.csv`: תמיד הקובץ העדכני, באותו שם. מערכת הסוכנים מושכת אותו.
- `archive\sales_daily_<תאריך_שעה>.csv`: עותק מכל ריצה.
- `export.log`: יומן ריצות, כולל שגיאות.

הקובץ נכתב קודם לשם זמני ורק אז מוחלף, כך שהמערכת לא תקרא אף פעם קובץ חצי כתוב.

## אם צריך לשנות

- **לספור לפי הסוכן שבכרטיס הלקוח** ולא לפי הסוכן שעל המסמך: ב-`sales_daily.sql` מצרפים
  `OCRD` ומחליפים את `H.SlpCode` ב-`C.SlpCode`.
- **פירוט לפי פריט או קבוצת פריטים** (ליעדים לפי מוצר): צריך לעבור לרמת שורות המסמך.
- **JSON או Excel** במקום CSV: אפשרי, תלוי מה מערכת הסוכנים יודעת לקרוא.
