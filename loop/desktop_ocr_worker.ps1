$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.DataWriter, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$asTaskUint = $asTaskGeneric.MakeGenericMethod([uint32])

function AwaitOp($op, $t) {
  return $asTaskGeneric.MakeGenericMethod($t).Invoke($null, @($op)).GetAwaiter().GetResult()
}

function Try-CreateEngineByTag([string]$tag) {
  if (-not $tag) { return $null }
  try {
    $lang = [Windows.Globalization.Language]::new($tag)
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
      return [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    }
  } catch {}
  return $null
}

function Convert-OcrResultToLines($res) {
  $outLines = New-Object System.Collections.ArrayList
  if ($null -eq $res) { return ,@() }
  foreach ($ln in $res.Lines) {
    $minX = 999999.0; $minY = 999999.0; $maxX = 0.0; $maxY = 0.0
    $words = New-Object System.Collections.ArrayList
    foreach ($w in $ln.Words) {
      $r = $w.BoundingRect
      if ($r.X -lt $minX) { $minX = $r.X }
      if ($r.Y -lt $minY) { $minY = $r.Y }
      if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
      if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
      $null = $words.Add(@{
        text = $w.Text
        bounds = @([int][Math]::Round($r.X), [int][Math]::Round($r.Y), [int][Math]::Round($r.Width), [int][Math]::Round($r.Height))
      })
    }
    if ($maxX -gt $minX -and $maxY -gt $minY) {
      $null = $outLines.Add(@{
        text = $ln.Text
        bounds = @([int][Math]::Round($minX), [int][Math]::Round($minY), [int][Math]::Round($maxX - $minX), [int][Math]::Round($maxY - $minY))
        words = @($words.ToArray())
      })
    }
  }
  return ,$outLines.ToArray()
}

$availTags = @()
try {
  $availTags = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { [string]$_.LanguageTag })
} catch {
  $availTags = @()
}

$zhEngine = $null
$zhTag = ""
$zhCandidates = @()
$zhCandidates += @($availTags | Where-Object { $_ -imatch '^zh-Hans-CN$' })
$zhCandidates += @($availTags | Where-Object { $_ -imatch '^zh-Hans' -and $_ -inotmatch '^zh-Hans-CN$' })
$zhCandidates += @($availTags | Where-Object { $_ -imatch '^zh(-|$)' -and $_ -inotmatch '^zh-Hans' })
$zhCandidates += @("zh-Hans-CN", "zh-Hans")
$seenZh = @{}
foreach ($tag in $zhCandidates) {
  if (-not $tag -or $seenZh.ContainsKey($tag)) { continue }
  $seenZh[$tag] = $true
  $eng = Try-CreateEngineByTag $tag
  if ($eng) {
    $zhEngine = $eng
    $zhTag = [string]$eng.RecognizerLanguage.LanguageTag
    break
  }
}

$enEngine = $null
$enTag = ""
$enCandidates = @()
$enCandidates += @($availTags | Where-Object { $_ -imatch '^en-US$' })
$enCandidates += @($availTags | Where-Object { $_ -imatch '^en(-|$)' -and $_ -inotmatch '^en-US$' })
$enCandidates += @("en-US", "en")
$seenEn = @{}
foreach ($tag in $enCandidates) {
  if (-not $tag -or $seenEn.ContainsKey($tag)) { continue }
  $seenEn[$tag] = $true
  $eng = Try-CreateEngineByTag $tag
  if ($eng) {
    $enEngine = $eng
    $enTag = [string]$eng.RecognizerLanguage.LanguageTag
    break
  }
}

$fallbackEngine = $null
$fallbackTag = ""
if (-not $zhEngine -and -not $enEngine) {
  try {
    $fallbackEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
  } catch {}
  if (-not $fallbackEngine) {
    foreach ($tag in $availTags) {
      $fallbackEngine = Try-CreateEngineByTag $tag
      if ($fallbackEngine) { break }
    }
  }
  if ($fallbackEngine) {
    $fallbackTag = [string]$fallbackEngine.RecognizerLanguage.LanguageTag
  }
}

$loadedLangs = New-Object System.Collections.ArrayList
if ($zhEngine) { $null = $loadedLangs.Add($zhTag) }
if ($enEngine) { $null = $loadedLangs.Add($enTag) }
if ($fallbackEngine -and $loadedLangs.Count -eq 0) { $null = $loadedLangs.Add($fallbackTag) }

if ($loadedLangs.Count -eq 0) {
  [Console]::Out.WriteLine('{"ready":false,"error":"no_ocr_language"}')
  [Console]::Out.Flush()
  exit 0
}

$primaryTag = [string]$loadedLangs[0]
$isBilingual = ($null -ne $zhEngine) -and ($null -ne $enEngine)
[Console]::Out.WriteLine((@{
  ready = $true
  lang = $primaryTag
  langs = @($loadedLangs)
  bilingual = $isBilingual
} | ConvertTo-Json -Compress))
[Console]::Out.Flush()

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $trimmed = $line.Trim()
  if (-not $trimmed) { continue }
  try {
    $req = $trimmed | ConvertFrom-Json
    if ($req.cmd -eq "quit") { break }
    $mode = "auto"
    if ($req.PSObject.Properties['mode'] -and $req.mode) {
      $mode = ([string]$req.mode).Trim().ToLowerInvariant()
    }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $bytes = [Convert]::FromBase64String([string]$req.pngBase64)
    $stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
    $writer = [Windows.Storage.Streams.DataWriter]::new($stream)
    $writer.WriteBytes($bytes)
    $null = $asTaskUint.Invoke($null, @($writer.StoreAsync())).GetAwaiter().GetResult()
    $null = $writer.DetachStream()
    $writer.Dispose()
    $stream.Seek(0)
    $decoder = AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = AwaitOp ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    try {
      if (($mode -eq "auto" -or $mode -eq "bilingual") -and $zhEngine -and $enEngine) {
        $zhRes = AwaitOp ($zhEngine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $enRes = AwaitOp ($enEngine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $zhLines = Convert-OcrResultToLines $zhRes
        $enLines = Convert-OcrResultToLines $enRes
        $sw.Stop()
        $payload = @{
          ok = $true
          lang = "$zhTag+$enTag"
          langs = @($zhTag, $enTag)
          ms = [int]$sw.ElapsedMilliseconds
          engineResults = @{
            zh = @{ lang = $zhTag; lines = $(if ($null -eq $zhLines) { @() } else { @($zhLines) }) }
            en = @{ lang = $enTag; lines = $(if ($null -eq $enLines) { @() } else { @($enLines) }) }
          }
        } | ConvertTo-Json -Compress -Depth 10
      } else {
        $chosenEngine = $null
        $chosenTag = ""
        if ($mode -eq "en" -and $enEngine) {
          $chosenEngine = $enEngine; $chosenTag = $enTag
        } elseif ($mode -eq "zh" -and $zhEngine) {
          $chosenEngine = $zhEngine; $chosenTag = $zhTag
        } elseif ($zhEngine) {
          $chosenEngine = $zhEngine; $chosenTag = $zhTag
        } elseif ($enEngine) {
          $chosenEngine = $enEngine; $chosenTag = $enTag
        } else {
          $chosenEngine = $fallbackEngine; $chosenTag = $fallbackTag
        }
        $singleRes = AwaitOp ($chosenEngine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $outLines = Convert-OcrResultToLines $singleRes
        $sw.Stop()
        $payload = @{
          ok = $true
          lang = $chosenTag
          langs = @($chosenTag)
          ms = [int]$sw.ElapsedMilliseconds
          lines = $(if ($null -eq $outLines) { @() } else { @($outLines) })
        } | ConvertTo-Json -Compress -Depth 8
      }
    } finally {
      $bmp.Dispose()
      $stream.Dispose()
    }
    [Console]::Out.WriteLine($payload)
    [Console]::Out.Flush()
  } catch {
    $errPayload = @{
      ok = $false
      error = $_.Exception.Message
    } | ConvertTo-Json -Compress
    [Console]::Out.WriteLine($errPayload)
    [Console]::Out.Flush()
  }
}
