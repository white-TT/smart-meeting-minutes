param(
    [Parameter(Mandatory = $true)]
    [string]$OutputDirectory,
    [string]$CaseId
)

$ErrorActionPreference = 'Stop'
$casesPath = Join-Path $PSScriptRoot 'eval_minutes_cases.json'
$cases = Get-Content -LiteralPath $casesPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($CaseId) {
    $cases = @($cases | Where-Object id -eq $CaseId)
    if ($cases.Count -eq 0) { throw "Unknown test case: $CaseId" }
}

# 直接读取已安装的普通话语音令牌，无需修改系统注册表。
$tokens = 'HKLM:\SOFTWARE\Microsoft\Speech_OneCore\Voices\Tokens'
$mandarin = Get-ChildItem -LiteralPath $tokens | Where-Object PSChildName -Match '_zhCN_' | Select-Object -First 1
if (!$mandarin) { throw 'Install a zh-CN speech voice in Windows, or supply a recorded WAV to evaluate_minutes.py.' }
$voice = New-Object -ComObject SAPI.SpVoice
$token = New-Object -ComObject SAPI.SpObjectToken
$token.SetId($mandarin.Name)
$voice.Voice = $token
New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
$OutputDirectory = (Resolve-Path -LiteralPath $OutputDirectory).ProviderPath

foreach ($item in $cases) {
    $path = Join-Path $OutputDirectory ($item.id + '.wav')
    if (Test-Path -LiteralPath $path) { throw "Output already exists: $path" }
    $stream = New-Object -ComObject SAPI.SpFileStream
    # 16 kHz 单声道 16 位 PCM。
    $stream.Format.Type = 18
    $stream.Open($path, 3)
    try {
        $voice.AudioOutputStream = $stream
        foreach ($segment in $item.segments) {
            $null = $voice.Speak($segment.text)
        }
    } finally {
        $stream.Close()
    }
    Write-Output $path
}
