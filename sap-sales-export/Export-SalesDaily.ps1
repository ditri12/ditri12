<#
.SYNOPSIS
  Exports daily sales from SAP Business One (SQL Server) to a CSV file
  that the sales-agent system reads.

.DESCRIPTION
  Runs sales_daily.sql (in the same folder as this script) and writes:
    <OutputFolder>\sales_daily.csv                    - always the latest file (fixed name)
    <OutputFolder>\archive\sales_daily_<stamp>.csv    - a dated copy of each run
    <OutputFolder>\export.log                         - run log
  The file is written to a temp name first and then renamed, so the agent
  system never reads a half-written file.

  Read-only: the script only runs a SELECT. It changes nothing in SAP.

.EXAMPLE
  .\Export-SalesDaily.ps1 -SqlServer "SAPSRV" -Database "SBO_MYCOMPANY" -OutputFolder "\\FILESRV\SalesExport"
#>
param(
    [Parameter(Mandatory = $true)] [string] $SqlServer,      # e.g. SAPSRV or SAPSRV\INSTANCE
    [Parameter(Mandatory = $true)] [string] $Database,       # the SAP company database, e.g. SBO_MYCOMPANY
    [Parameter(Mandatory = $true)] [string] $OutputFolder,   # folder the agent system reads from

    # Start of the exported range. Default: 1 January of the current year.
    [datetime] $FromDate = (Get-Date -Day 1 -Month 1).Date,

    # SQL login (optional). If omitted, Windows authentication of the account running the task is used.
    [string] $SqlUser,
    [string] $SqlPasswordFile,   # file with the password encrypted by Protect-SqlPassword (see README)

    [string] $Delimiter = ",",
    [switch] $Utf8Bom,           # add a BOM (helps Excel show Hebrew; some systems prefer no BOM)
    [int]    $KeepArchiveDays = 30
)

$ErrorActionPreference = "Stop"
$inv = [System.Globalization.CultureInfo]::InvariantCulture

New-Item -ItemType Directory -Force -Path $OutputFolder | Out-Null
$archiveDir = Join-Path $OutputFolder "archive"
New-Item -ItemType Directory -Force -Path $archiveDir | Out-Null
$logFile = Join-Path $OutputFolder "export.log"

function Write-Log([string] $msg) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $logFile -Value $line -Encoding UTF8
    Write-Host $line
}

function ConvertTo-CsvField($value) {
    if ($null -eq $value -or $value -is [System.DBNull]) { return '""' }
    if ($value -is [decimal] -or $value -is [double] -or $value -is [single]) {
        $s = ([decimal]$value).ToString("0.00", $inv)
    } elseif ($value -is [datetime]) {
        $s = $value.ToString("yyyy-MM-dd", $inv)
    } else {
        $s = [string]$value
    }
    return '"' + $s.Replace('"', '""') + '"'
}

try {
    Write-Log "Start. Server=$SqlServer DB=$Database From=$($FromDate.ToString('yyyy-MM-dd'))"

    $sqlPath = Join-Path $PSScriptRoot "sales_daily.sql"
    $query = Get-Content -Path $sqlPath -Raw -Encoding UTF8

    if ($SqlUser) {
        if (-not $SqlPasswordFile) { throw "SqlUser was given without SqlPasswordFile." }
        $secure = Get-Content $SqlPasswordFile | ConvertTo-SecureString
        $plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
                    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
        $connStr = "Server=$SqlServer;Database=$Database;User ID=$SqlUser;Password=$plain;Application Name=SalesDailyExport;"
    } else {
        $connStr = "Server=$SqlServer;Database=$Database;Integrated Security=SSPI;Application Name=SalesDailyExport;"
    }

    $conn = New-Object System.Data.SqlClient.SqlConnection $connStr
    $cmd = $conn.CreateCommand()
    $cmd.CommandText = $query
    $cmd.CommandTimeout = 600
    $p = $cmd.Parameters.Add("@FromDate", [System.Data.SqlDbType]::Date)
    $p.Value = $FromDate.Date

    $table = New-Object System.Data.DataTable
    $conn.Open()
    try {
        $reader = $cmd.ExecuteReader()
        $table.Load($reader)
    } finally {
        $conn.Close()
    }

    $sb = New-Object System.Text.StringBuilder
    $headers = $table.Columns | ForEach-Object { '"' + $_.ColumnName + '"' }
    [void]$sb.AppendLine(($headers -join $Delimiter))
    foreach ($row in $table.Rows) {
        $fields = foreach ($col in $table.Columns) { ConvertTo-CsvField $row[$col] }
        [void]$sb.AppendLine(($fields -join $Delimiter))
    }

    $encoding = New-Object System.Text.UTF8Encoding($Utf8Bom.IsPresent)
    $finalFile = Join-Path $OutputFolder "sales_daily.csv"
    $tempFile  = Join-Path $OutputFolder "sales_daily.csv.tmp"
    [System.IO.File]::WriteAllText($tempFile, $sb.ToString(), $encoding)
    Move-Item -Path $tempFile -Destination $finalFile -Force

    $stamp = Get-Date -Format "yyyyMMdd_HHmm"
    Copy-Item $finalFile (Join-Path $archiveDir "sales_daily_$stamp.csv") -Force

    Get-ChildItem $archiveDir -Filter "sales_daily_*.csv" |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepArchiveDays) } |
        Remove-Item -Force

    Write-Log "Done. Rows=$($table.Rows.Count) File=$finalFile"
    exit 0
}
catch {
    Write-Log "ERROR: $($_.Exception.Message)"
    exit 1
}
