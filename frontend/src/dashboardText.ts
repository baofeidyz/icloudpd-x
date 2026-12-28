import { t, locale, type Locale } from './i18n'

// Each row uses the same order as LOCALES.
const column: Record<Locale, number> = { 'zh-Hans': 0, 'zh-Hant': 1, en: 2, ja: 3, ko: 4 }
const copy = {
  completeInventory: [
    '已获取完整清单',
    '已取得完整清單',
    'Inventory complete',
    '一覧を取得済み',
    '전체 목록 수집 완료',
  ],
  partialInventory: [
    '仅获取部分清单',
    '僅取得部分清單',
    'Partial inventory',
    '一覧を一部取得',
    '일부 목록만 수집됨',
  ],
  scan: ['扫描', '掃描', 'Scans', 'スキャン', '스캔'],
  verify: ['校验', '驗證', 'Verification', '検証', '검증'],
  backup: ['备份', '備份', 'Backup', 'バックアップ', '백업'],
  history: ['全部历史', '全部歷史', 'All history', '全履歴', '전체 기록'],
  lastScan: ['上次扫描', '上次掃描', 'Last scan', '前回のスキャン', '최근 스캔'],
  nextScan: ['下次计划扫描', '下次排程掃描', 'Next scheduled scan', '次の予定', '다음 예약 스캔'],
  mode: ['扫描模式', '掃描模式', 'Scan mode', 'モード', '스캔 방식'],
  baseline: ['最近全量扫描', '最近完整掃描', 'Last full scan', '前回の全件スキャン', '최근 전체 스캔'],
  duration: ['耗时', '耗時', 'Duration', '所要時間', '소요 시간'],
  observed: ['扫描项目', '掃描項目', 'Items scanned', '検出項目', '스캔 항목'],
  changes: ['变更项目', '變更項目', 'Items changed', '変更項目', '변경 항목'],
  lastVerify: ['上次校验', '上次驗證', 'Last check', '前回の検証', '최근 검증'],
  nextVerify: ['下次计划校验', '下次排程驗證', 'Next scheduled check', '次の予定', '다음 예약 검증'],
  method: ['校验方式', '驗證方式', 'Method', '検証方法', '검증 방식'],
  checked: ['已检查文件', '已檢查檔案', 'Files checked', '検証済み', '검사한 파일'],
  result: ['校验结果', '驗證結果', 'Result', '検証結果', '검증 결과'],
  clean: ['未发现异常', '未發現異常', 'No issues found', '異常なし', '이상 없음'],
  download: ['上次下载', '上次下載', 'Last download', '前回のダウンロード', '최근 다운로드'],
  pending: ['待下载文件', '待下載檔案', 'Pending files', '未取得ファイル', '대기 파일'],
  estimate: ['预计下载量', '預計下載量', 'Estimated size', '推定転送量', '예상 용량'],
  failed: ['失败任务', '失敗任務', 'Failed tasks', '失敗したタスク', '실패한 작업'],
  free: ['磁盘剩余', '磁碟剩餘', 'Free space', '空き容量', '남은 공간'],
  after: ['备份后预计剩余', '備份後預計剩餘', 'Est. free after backup', '完了後の空き予測', '백업 후 예상 여유'],
  low: ['空间不足', '空間不足', 'Insufficient space', '容量不足', '공간 부족'],
  online: ['iCloud 已连接', 'iCloud 已連線', 'iCloud connected', 'iCloud 接続済み', 'iCloud 연결됨'],
  auto: ['自动扫描', '自動掃描', 'Auto scan', '自動スキャン', '자동 스캔'],
  periodic: ['定期校验', '定期驗證', 'Scheduled checks', '定期検証', '정기 검증'],
  on: ['已开启', '已開啟', 'On', '有効', '켜짐'],
  off: ['已关闭', '已關閉', 'Off', '無効', '꺼짐'],
  inactive: ['未调度', '未排程', 'Not scheduled', '未設定', '예약 없음'],
  local: [
    '清单文件已全部在本机',
    '清單檔案已全部在本機',
    'All listed files are local',
    '一覧のファイルはすべて保存済みです',
    '목록의 모든 파일이 로컬에 있습니다',
  ],
  idle: ['同步待命', '同步待命', 'Sync idle', '同期待機中', '동기화 대기'],
  paused: ['同步已暂停', '同步已暫停', 'Sync paused', '同期停止中', '동기화 중지됨'],
  none: ['暂无记录', '暫無記錄', 'No records', '記録なし', '기록 없음'],
  loading: ['加载中…', '載入中…', 'Loading…', '読み込み中…', '불러오는 중…'],
  cancelled: ['已取消', '已取消', 'Cancelled', 'キャンセル済み', '취소됨'],
  incomplete: ['扫描未完成', '掃描未完成', 'Incomplete scan', 'スキャン未完了', '스캔 미완료'],
  initial: ['尚未扫描图库', '尚未掃描圖庫', 'Library not scanned yet', '未スキャン', '아직 스캔하지 않음'],
  scanning: ['正在扫描图库', '正在掃描圖庫', 'Scanning library', 'ライブラリをスキャン中', '보관함 스캔 중'],
  coverage: [
    '未能获取完整清单',
    '未能取得完整清單',
    'Incomplete inventory',
    '一覧の取得が未完了',
    '목록 수집 미완료',
  ],
  mismatch: [
    '两次扫描结果不一致',
    '兩次掃描結果不一致',
    'Scans differ',
    'スキャン結果が不一致',
    '스캔 결과 불일치',
  ],
  confirm: [
    '等待再次扫描确认',
    '等待再次掃描確認',
    'Awaiting confirmation scan',
    '再スキャン待ち',
    '확인 스캔 대기',
  ],
  empty: [
    '所选图库为空',
    '所選圖庫為空',
    'Selected library is empty',
    '選択したライブラリは空です',
    '선택한 보관함이 비어 있음',
  ],
  missing: [
    '{n} 个文件待备份',
    '{n} 個檔案待備份',
    'Files to back up: {n}',
    '未バックアップ {n} 件',
    '백업 대기 파일 {n}개',
  ],
  downloading: ['正在下载文件', '正在下載檔案', 'Downloading files', 'ダウンロード中', '파일 다운로드 중'],
  queued: ['文件排队中', '檔案排隊中', 'Files queued', 'ファイル待機中', '파일 대기 중'],
  unverified: [
    '{n} 个文件待校验',
    '{n} 個檔案待驗證',
    'Files to verify: {n}',
    '未検証 {n} 件',
    '검증 대기 파일 {n}개',
  ],
  corrupt: ['{n} 个文件损坏', '{n} 個檔案損壞', 'Corrupt files: {n}', '破損ファイル {n} 件', '손상 파일 {n}개'],
  unknown: [
    '暂时无法确认备份是否完整',
    '暫時無法確認備份是否完整',
    'Backup completeness unknown',
    'バックアップ完了を確認できません',
    '백업 완료 확인 불가',
  ],
  auth: [
    '需要登录 iCloud',
    '需要登入 iCloud',
    'Sign in to iCloud',
    'iCloud にサインインしてください',
    'iCloud 로그인 필요',
  ],
  retry: [
    '{n} 个任务等待重试',
    '{n} 個任務等待重試',
    'Awaiting retry: {n}',
    '再試行待ち {n} 件',
    '재시도 대기 {n}개',
  ],
  failures: ['{n} 个任务失败', '{n} 個任務失敗', 'Failed tasks: {n}', '失敗 {n} 件', '작업 실패 {n}개'],
  done: ['备份完成，已验证', '備份完成，已驗證', 'Backup verified', 'バックアップ検証済み', '백업 검증 완료'],
  all: [
    '全部账号备份已验证',
    '全部帳號備份已驗證',
    'All accounts verified',
    '全アカウント検証済み',
    '모든 계정 검증 완료',
  ],
  scanHelp: [
    '请检查所选图库和扫描历史，再点击「立即扫描」获取最新清单。',
    '請檢查圖庫和掃描歷史，再執行掃描。',
    'Check library scope and scan history, then scan again.',
    '対象と履歴を確認し再スキャンしてください。',
    '범위와 기록을 확인하고 다시 스캔하세요.',
  ],
  resumeHelp: [
    '点击「恢复备份」继续处理待备份文件。',
    '點選「恢復備份」繼續。',
    'Resume backup to continue.',
    'バックアップを再開してください。',
    '백업을 재개하세요.',
  ],
  waitHelp: [
    '任务会自动继续，可在仪表盘查看进度。',
    '任務會自動繼續，可在儀表板查看進度。',
    'Track automatic progress on the dashboard.',
    '進捗はダッシュボードで確認できます。',
    '대시보드에서 진행 상황을 확인하세요.',
  ],
  loginHelp: [
    '请在 iCloud 认证页完成登录。',
    '請在 iCloud 認證頁完成登入。',
    'Sign in on the iCloud authentication page.',
    'iCloud 認証画面でログインしてください。',
    'iCloud 인증 페이지에서 로그인하세요.',
  ],
  retryHelp: [
    '请在备份历史中查看错误，处理后点击「重试全部失败」。',
    '檢查備份歷史並修正錯誤，再重試失敗任務。',
    'Review backup history, fix errors and retry failed tasks.',
    '履歴で原因を確認し再試行してください。',
    '백업 기록의 오류를 수정하고 다시 시도하세요.',
  ],
  verifyHelp: [
    '请在校验报告中查看文件详情，必要时重新校验。',
    '請查看驗證報告，必要時重新驗證。',
    'Review the verification report and recheck if needed.',
    '検証レポートを確認してください。',
    '검증 보고서를 확인하세요.',
  ],
  backupHelp: [
    '点击「开始备份」可下载缺少的文件。',
    '點選「開始備份」下載缺少的檔案。',
    'Start backup to download missing files.',
    'バックアップを開始してください。',
    '백업을 시작하세요.',
  ],
  doneHelp: [
    '当前清单中的必需文件均已通过校验，两次扫描结果一致。',
    '必要檔案已通過驗證，兩次掃描結果一致。',
    'Required files verified and both scans agree.',
    '必要なファイルを検証し、スキャン結果が一致しました。',
    '필수 파일이 검증되었고 스캔 결과가 일치합니다.',
  ],
  confirmHelp: [
    '需要再次扫描并对比清单，才能确认备份完整。',
    '需要再次掃描並比對清單。',
    'Another scan is needed to confirm the inventory.',
    '一覧の確認に再スキャンが必要です。',
    '목록 확인을 위해 다시 스캔해야 합니다.',
  ],
  scope: [
    '全部账号 · 各项显示最近一次记录',
    '全部帳號 · 各項顯示最近一次記錄',
    'All accounts · latest record per activity',
    '全アカウントの各項目の最新記録',
    '전체 계정 · 활동별 최신 기록',
  ],
} satisfies Record<string, [string, string, string, string, string]>

export type DashboardKey = keyof typeof copy
export function d(key: DashboardKey, n = 0) {
  return copy[key][column[locale.value]].replace('{n}', n.toLocaleString(locale.value))
}

export function outcome(state: string) {
  if (state === 'CANCELLED') return d('cancelled')
  if (state === 'INCOMPLETE') return d('incomplete')
  if (['SCANNING', 'CREATED', 'VALIDATING'].includes(state)) return d('scanning')
  if (['COMPLETE', 'COMPLETED'].includes(state)) return t('v.check.SUCCEEDED')
  if (['FAILED', 'INTERRUPTED', 'RUNNING'].includes(state)) return t('v.check.' + state)
  return t('v.scans.unknown')
}

export function coverageLabel(state: string | null) {
  if (!state) return '—'
  if (state === 'COMPLETE_OBSERVED') return d('completeInventory')
  if (state === 'PARTIAL') return d('partialInventory')
  if (state === 'INCREMENTAL') return t('v.check.incremental')
  return t('v.scans.unknown')
}
