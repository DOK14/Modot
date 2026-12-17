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

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {
  foreach ($tag in @("zh-Hans-CN", "en-US")) {
    $lang = [Windows.Globalization.Language]::new($tag)
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
      $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
      if ($engine) { break }
    }
  }
}

if (-not $engine) {
  [Console]::Out.WriteLine('{"ready":false,"error":"no_ocr_language"}')
  [Console]::Out.Flush()
  exit 0
}

$langTag = $engine.RecognizerLanguage.LanguageTag
[Console]::Out.WriteLine((@{ ready = $true; lang = $langTag } | ConvertTo-Json -Compress))
[Console]::Out.Flush()

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $trimmed = $line.Trim()
  if (-not $trimmed) { continue }
  try {
    $req = $trimmed | ConvertFrom-Json
    if ($req.cmd -eq "quit") { break }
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
    $res = AwaitOp ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    $bmp.Dispose()
    $stream.Dispose()
    $sw.Stop()

    $outLines = New-Object System.Collections.ArrayList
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
          words = @($words)
        })
      }
    }
    $payload = @{
      ok = $true
      lang = $langTag
      ms = [int]$sw.ElapsedMilliseconds
      lines = @($outLines)
    } | ConvertTo-Json -Compress -Depth 6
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
