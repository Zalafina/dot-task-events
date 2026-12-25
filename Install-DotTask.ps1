[CmdletBinding()]
param(
  [switch]$Uninstall,
  [switch]$NoPath,
  [string]$Destination = (Join-Path $env:LOCALAPPDATA 'DotTaskEvents-CLI')
)
$ErrorActionPreference = 'Stop'
$utf = New-Object System.Text.UTF8Encoding($false)
$root = [IO.Path]::GetFullPath($Destination).TrimEnd('\')
$local = [IO.Path]::GetFullPath($env:LOCALAPPDATA).TrimEnd('\')
if (-not $root.StartsWith($local+'\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Install destination must be a private subdirectory of LOCALAPPDATA.' }
$marker = Join-Path $root 'installer.json'
$owned = @('dot-task.exe','dot_task.py','dot_events.py','python-path.txt','installer.json')
function Same-Path([string]$a,[string]$b) {
  return [string]::Equals($a.Trim().TrimEnd('\'),$b.Trim().TrimEnd('\'),[StringComparison]::OrdinalIgnoreCase)
}

function Compute-UserPath([string]$Raw,[string]$Target,[bool]$Remove) {
  $parts=@($Raw -split ';')
  $matching=@($parts | Where-Object { Same-Path $_ $Target })
  if($Remove){
    if($matching.Count -eq 0){ return @{Changed=$false;Value=$Raw} }
    return @{Changed=$true;Value=(@($parts | Where-Object { -not (Same-Path $_ $Target) }) -join ';')}
  }
  if($matching.Count -gt 0){return @{Changed=$false;Value=$Raw}}
  $value=if(-not $Raw){$Target}elseif($Raw.EndsWith(';')){$Raw+$Target}else{$Raw+';'+$Target}
  return @{Changed=$true;Value=$value}
}

function Check-NoReparse([string]$path){
  $cur=$path
  while($cur -and $cur.StartsWith($local,[StringComparison]::OrdinalIgnoreCase)){
    if(Test-Path -LiteralPath $cur) {
      $item=Get-Item -LiteralPath $cur -Force
      if($item.Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Reparse point in private installation destination.'}
    }
    if(Same-Path $cur $local){break}
    $cur=Split-Path -Path $cur -Parent
  }
}
Check-NoReparse $root
$previous=$null
if(Test-Path -LiteralPath $root){
  if(-not (Test-Path -LiteralPath $marker -PathType Leaf)){throw 'Existing destination does not have a Dot Task Events installer marker; refusing to overwrite.'}
  foreach($entry in @(Get-ChildItem -LiteralPath $root -Force)){
    if($entry.PSIsContainer -or $entry.Name -notin $owned -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)){throw 'Unexpected file in installation destination; refusing to change it.'}
  }
  $previous=Get-Content -LiteralPath $marker -Raw -Encoding UTF8 | ConvertFrom-Json
  if($previous.product -ne 'dot-task-events-cli-v1'){throw 'Unknown installer marker; refusing to change it.'}
}
function Edit-UserPath([bool]$remove){
  $reg=[Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment',$true)
  if($null -eq $reg){throw 'Cannot open your user Environment registry key.'}
  try {
    $raw=[string]$reg.GetValue('Path','',[Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    $edit=Compute-UserPath $raw $root $remove
    if($remove) {
      $current=Compute-UserPath $env:Path $root $true
      if($current.Changed){$env:Path=$current.Value}
    } else {
      $current=Compute-UserPath $env:Path $root $false
      if($current.Changed){$env:Path=$current.Value}
    }
    if(-not $edit.Changed){return $false}
    $new=$edit.Value
    $kind=if($reg.GetValueNames() -contains 'Path'){$reg.GetValueKind('Path')}else{[Microsoft.Win32.RegistryValueKind]::ExpandString}
    $reg.SetValue('Path',$new,$kind)
  } finally {$reg.Dispose()}
  try{
    if(-not ('DotTaskEnvNotify' -as [type])){
      Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices; public class DotTaskEnvNotify { [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)] public static extern IntPtr SendMessageTimeout(IntPtr h,uint m,UIntPtr w,string l,uint f,uint t,out UIntPtr result); }'
    }
    $ignored=[UIntPtr]::Zero
    [void][DotTaskEnvNotify]::SendMessageTimeout([IntPtr]0xffff,0x1A,[UIntPtr]::Zero,'Environment',2,1000,[ref]$ignored)
  }catch{Write-Warning 'Restart other terminals to detect your updated user PATH.'}
  return $true
}
if($Uninstall){
  if(-not $previous){Write-Output 'dot-task CLI is not installed here.';return}
  if($previous.path_added -and -not $NoPath){[void](Edit-UserPath $true)}
  foreach($name in $owned){
    $path=Join-Path $root $name
    if(Test-Path -LiteralPath $path -PathType Leaf){Remove-Item -LiteralPath $path}
  }
  if(-not @(Get-ChildItem -LiteralPath $root -Force).Count){Remove-Item -LiteralPath $root}
  Write-Output 'dot-task CLI removed. Service, tunnel, subscriptions and private task state were not changed.'
  return
}
if(-not $NoPath){
  $already=Get-Command dot-task -ErrorAction SilentlyContinue
  if($already -and (-not $already.Source -or -not (Same-Path $already.Source (Join-Path $root 'dot-task.exe')))){throw 'Another dot-task command already exists; refusing to shadow it.'}
}
$python=(Get-Command python.exe -ErrorAction Stop).Source
& $python -B -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,13) else 1)'
if($LASTEXITCODE -ne 0){throw 'Python 3.13 or newer is required.'}
$compiler=Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if(-not (Test-Path -LiteralPath $compiler -PathType Leaf)){$compiler=Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe'}
if(-not (Test-Path -LiteralPath $compiler -PathType Leaf)){throw 'Windows .NET Framework compiler missing; no software was downloaded or installed.'}
$stage=Join-Path $local ('dot-task-cli-build-'+[Guid]::NewGuid().ToString('N'))
Check-NoReparse $stage
New-Item -Path $stage -ItemType Directory | Out-Null
try {
  foreach($name in @('dot_task.py','dot_events.py')){Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $stage}
  [IO.File]::WriteAllText((Join-Path $stage 'python-path.txt'),$python,$utf)
  $native=Join-Path $stage 'dot-task.exe'
  & $compiler /nologo /target:exe "/out:$native" (Join-Path $PSScriptRoot 'DotTaskLauncher.cs')
  if($LASTEXITCODE -ne 0){throw 'Could not compile launcher.'}
  & $native --help | Out-Null
  if($LASTEXITCODE -ne 0){throw 'CLI self-check failed.'}
  if(-not (Test-Path -LiteralPath $root)){New-Item -Path $root -ItemType Directory | Out-Null}
  foreach($name in @('dot-task.exe','dot_task.py','dot_events.py','python-path.txt')){Copy-Item -LiteralPath (Join-Path $stage $name) -Destination (Join-Path $root $name) -Force}
  $pathAdded=[bool]($previous -and $previous.path_added)
  [IO.File]::WriteAllText($marker,(@{product='dot-task-events-cli-v1';path_added=$pathAdded}|ConvertTo-Json -Compress),$utf)
  if(-not $NoPath){$pathAdded=([bool](Edit-UserPath $false) -or $pathAdded)}
  [IO.File]::WriteAllText($marker,(@{product='dot-task-events-cli-v1';path_added=$pathAdded}|ConvertTo-Json -Compress),$utf)
  Write-Output "dot-task installed: $root"
  if($NoPath){Write-Output 'Per-user PATH not changed (-NoPath).'}else{Write-Output 'Your user PATH is ready. Reopen other agents/terminals if necessary.'}
  Write-Output 'No service or tunnel was started, and no subscription or task was created.'
} finally {
  foreach($name in @('dot-task.exe','dot_task.py','dot_events.py','python-path.txt')){
    $p=Join-Path $stage $name
    if(Test-Path -LiteralPath $p -PathType Leaf){Remove-Item -LiteralPath $p}
  }
  if((Test-Path -LiteralPath $stage) -and -not @(Get-ChildItem -LiteralPath $stage -Force).Count){Remove-Item -LiteralPath $stage}
}
