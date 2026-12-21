import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiError, apiMessage } from './apiError';
import { buildChangedTree, expandUnitSelection, groupChangedUnits, toggleUnitSelection, type ChangedTreeResult, type ChangedUnit } from './changedTree';
import {
  commitMessageProblem, commitSelected, readGitLog, readWorkingChanges, refreshSelection, requiredPaths,
  type GitLog, type GitScope, type GitWorkingChanges,
} from './gitChanges';
import { readProjectStructure, type ProjectStructure } from './projectStructure';
import { applyFolderPrefs, buildTree, readFolderPrefs, type FolderPrefs } from './projectTree';
import { readPreset, type TreeRules } from './treeRules';
import type { GitStatus } from './workspace';
import { useWorkspaceNotice } from './WorkspaceChrome';
import { t } from './i18n';

export type SidebarTab = 'tree' | 'changes' | 'history';

export interface WorkspaceChangesState {
  changes: GitWorkingChanges | null;
  changedTree: ChangedTreeResult;
  units: ChangedUnit[];
  selected: ReadonlySet<string>;
  chosenPaths: string[];
  chosenUnitCount: number;
  allChecked: boolean;
  activeUnitKey: string | null;
  activeUnit: ChangedUnit | null;
  message: string;
  problem: string | null;
  busy: boolean;
  blocked: boolean;
  loading: boolean;
  error: string;
  notice: string;
  noticeId: number;
  dismissNotice: () => void;
  notify: (message: string) => void;
  setMessage: (value: string) => void;
  toggleUnit: (paths: string[]) => void;
  toggleAll: () => void;
  selectUnit: (key: string) => void;
  submit: () => Promise<void>;
  refresh: () => Promise<void>;
}

export interface WorkspaceHistoryState {
  commits: GitLog['commits'];
  cursor: string | null;
  loading: boolean;
  error: string;
  selectedOid: string | null;
  selectedCommit: GitLog['commits'][number] | null;
  selectCommit: (oid: string) => void;
  loadMore: () => Promise<void>;
  refresh: () => Promise<void>;
}

export interface WorkspaceGitState {
  changes: WorkspaceChangesState;
  history: WorkspaceHistoryState;
}

/**
 * Shared state for the sidebar 변경 사항 / 커밋 이력 tabs and the inline right-hand diff/commit viewer,
 * avoiding duplicate network calls and keeping selection, commit form and active view synchronized.
 */
export function useWorkspaceGit(scope: GitScope, git: GitStatus | null, tab: SidebarTab, onCommitted?: () => void): WorkspaceGitState {
  const onCommittedRef = useRef(onCommitted);
  onCommittedRef.current = onCommitted;

  // --- Changes state ---
  const [changes, setChanges] = useState<GitWorkingChanges | null>(null);
  const [structure, setStructure] = useState<ProjectStructure | null>(null);
  const [rules, setRules] = useState<TreeRules>(() => readPreset(scope.projectId));
  const [folderPrefs, setFolderPrefs] = useState<FolderPrefs>(() => readFolderPrefs(scope.projectId, readPreset(scope.projectId)));
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [activeUnitKey, setActiveUnitKey] = useState<string | null>(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [changesLoading, setChangesLoading] = useState(false);
  const [changesError, setChangesError] = useState('');
  const { notice, noticeId, setNotice, dismissNotice } = useWorkspaceNotice();
  const previousChanges = useRef<GitWorkingChanges | null>(null);
  const selectionRef = useRef(selected);
  selectionRef.current = selected;
  const ticket = useRef<{ fingerprint: string; key: string } | null>(null);
  const changesRequestId = useRef(0);

  // --- History state ---
  const [commits, setCommits] = useState<GitLog['commits']>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState('');
  const [selectedOid, setSelectedOid] = useState<string | null>(null);
  const historyRequestId = useRef(0);

  // Reset per-project state when scope changes.
  useEffect(() => {
    setChanges(null);
    setStructure(null);
    setSelected(new Set());
    setActiveUnitKey(null);
    setMessage('');
    setChangesError('');
    dismissNotice();
    previousChanges.current = null;
    ticket.current = null;
    setCommits([]);
    setCursor(null);
    setHistoryError('');
    setSelectedOid(null);
  }, [scope.projectId, dismissNotice]);

  const syncTreePrefs = useCallback(() => {
    const nextRules = readPreset(scope.projectId);
    setRules(nextRules);
    setFolderPrefs(readFolderPrefs(scope.projectId, nextRules));
  }, [scope.projectId]);

  const loadChanges = useCallback(async (signal?: AbortSignal) => {
    const requestId = ++changesRequestId.current;
    syncTreePrefs();
    setChangesLoading(true);
    try {
      const [workingResult, structureResult] = await Promise.allSettled([
        readWorkingChanges(scope, signal),
        readProjectStructure(scope, signal),
      ]);
      if (signal?.aborted || requestId !== changesRequestId.current) return;
      if (workingResult.status === 'rejected') throw workingResult.reason;
      const working = workingResult.value;
      const nextSelected = expandUnitSelection(
        working.files,
        refreshSelection(previousChanges.current?.files ?? null, working.files, selectionRef.current),
      );
      previousChanges.current = working;
      setSelected(nextSelected);
      setChanges(working);
      if (structureResult.status === 'fulfilled') setStructure(structureResult.value);
      setChangesError('');
    } catch (problem) {
      if (!signal?.aborted && requestId === changesRequestId.current) setChangesError(apiMessage(problem));
    } finally {
      if (!signal?.aborted && requestId === changesRequestId.current) setChangesLoading(false);
    }
  }, [scope.projectId, syncTreePrefs]);

  useEffect(() => {
    if (tab !== 'changes') return;
    const controller = new AbortController();
    void loadChanges(controller.signal);
    return () => controller.abort();
  }, [tab, loadChanges, git?.generation, git?.head]);

  const files = changes?.files ?? [];
  const units = useMemo(() => groupChangedUnits(files), [files]);
  const arranged = useMemo(() => (structure ? applyFolderPrefs(buildTree(structure, rules).nodes, folderPrefs) : []), [structure, rules, folderPrefs]);
  const changedTree = useMemo(() => buildChangedTree(arranged, units), [arranged, units]);

  // Keep activeUnitKey pointing to an existing unit (defaulting to first in tree order).
  useEffect(() => {
    if (!changedTree.orderedUnits.length) {
      setActiveUnitKey(null);
      return;
    }
    setActiveUnitKey(current => (current && changedTree.unitsByKey.has(current) ? current : changedTree.orderedUnits[0].key));
  }, [changedTree]);

  const activeUnit = activeUnitKey ? changedTree.unitsByKey.get(activeUnitKey) ?? null : null;
  const chosenPaths = useMemo(() => files.filter(file => selected.has(file.path)).map(file => file.path), [files, selected]);
  const chosenUnitCount = useMemo(() => units.filter(unit => unit.paths.every(path => selected.has(path))).length, [units, selected]);
  const allChecked = files.length > 0 && chosenPaths.length === files.length;
  const blocked = !!changes && (changes.status.recovery_required || changes.status.reconciliation_required);
  const problem = commitMessageProblem(message);

  const toggleUnit = useCallback((unitPaths: string[]) => {
    setSelected(current => toggleUnitSelection(files, current, unitPaths));
  }, [files]);

  const toggleAll = useCallback(() => {
    setSelected(allChecked ? new Set() : new Set(files.map(file => file.path)));
  }, [allChecked, files]);

  const submit = useCallback(async () => {
    if (!changes || !chosenPaths.length || problem || changesLoading || busy || blocked) return;
    const fingerprint = JSON.stringify([chosenPaths, message.trim(), changes.generation]);
    if (ticket.current?.fingerprint !== fingerprint) ticket.current = { fingerprint, key: crypto.randomUUID() };
    setBusy(true);
    setChangesError('');
    setNotice('');
    try {
      const result = await commitSelected(scope, chosenPaths, message, changes.generation, ticket.current.key);
      ticket.current = null;
      setMessage('');
      // Files restored to HEAD's content (ADR 0120 되살리기) leave the list without a new commit.
      setNotice(result.commit_oid === changes.head
        ? t('HEAD와 같은 파일 {count}개를 새 커밋 없이 목록에서 정리했습니다.', { count: result.paths.length })
        : t('커밋했습니다 · {oid} · 파일 {count}개', { oid: result.commit_oid.slice(0, 7), count: result.paths.length }));
      onCommittedRef.current?.();
      await loadChanges();
    } catch (caught) {
      const required = requiredPaths(caught);
      if (required.length) {
        setSelected(current => expandUnitSelection(files, new Set([...current, ...required])));
        setChangesError(t('{message} 함께 바뀐 파일 {count}개를 같이 골랐습니다. 다시 확인하고 커밋해 주세요.', { message: apiMessage(caught), count: required.length }));
      } else if (caught instanceof ApiError && caught.code === 'changes_changed') {
        await loadChanges();
        setNotice(t('변경 목록을 다시 확인한 뒤 커밋해 주세요.'));
      } else {
        setChangesError(apiMessage(caught));
      }
    } finally {
      setBusy(false);
    }
  }, [changes, chosenPaths, problem, changesLoading, busy, blocked, message, scope, files, loadChanges, setNotice]);

  // --- History loading ---
  const loadHistory = useCallback(async (next: string | null, signal?: AbortSignal) => {
    const requestId = ++historyRequestId.current;
    setHistoryLoading(true);
    try {
      const value = await readGitLog(scope, next, signal);
      if (signal?.aborted || requestId !== historyRequestId.current) return;
      setCommits(current => (next ? [...current, ...value.commits.filter(item => !current.some(known => known.oid === item.oid))] : value.commits));
      setCursor(value.next_cursor);
      setHistoryError('');
    } catch (caught) {
      if (!signal?.aborted && requestId === historyRequestId.current) setHistoryError(apiMessage(caught));
    } finally {
      if (!signal?.aborted && requestId === historyRequestId.current) setHistoryLoading(false);
    }
  }, [scope.projectId]);

  useEffect(() => {
    if (tab !== 'history') return;
    const controller = new AbortController();
    void loadHistory(null, controller.signal);
    return () => controller.abort();
  }, [tab, loadHistory, git?.head]);

  useEffect(() => {
    if (!commits.length) {
      setSelectedOid(null);
      return;
    }
    setSelectedOid(current => (current && commits.some(commit => commit.oid === current) ? current : commits[0].oid));
  }, [commits]);

  const selectedCommit = selectedOid ? commits.find(commit => commit.oid === selectedOid) ?? null : null;

  return {
    changes: {
      changes,
      changedTree,
      units,
      selected,
      chosenPaths,
      chosenUnitCount,
      allChecked,
      activeUnitKey,
      activeUnit,
      message,
      problem,
      busy,
      blocked,
      loading: changesLoading,
      error: changesError,
      notice,
      noticeId,
      dismissNotice,
      notify: setNotice,
      setMessage,
      toggleUnit,
      toggleAll,
      selectUnit: setActiveUnitKey,
      submit,
      refresh: () => loadChanges(),
    },
    history: {
      commits,
      cursor,
      loading: historyLoading,
      error: historyError,
      selectedOid,
      selectedCommit,
      selectCommit: setSelectedOid,
      loadMore: () => (cursor ? loadHistory(cursor) : Promise.resolve()),
      refresh: () => loadHistory(null),
    },
  };
}
