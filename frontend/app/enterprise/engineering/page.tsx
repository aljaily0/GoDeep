"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useState } from "react";
import { Button } from "../../_design-system/components/Button";
import { Drawer } from "../../_design-system/components/Drawer";
import { FilterBar, FilterSearch, FilterSelect } from "../../_design-system/components/FilterBar";
import { Input } from "../../_design-system/components/Field";
import { Icon } from "../../_design-system/components/Icon";
import { EmptyState, LoadingState, UnavailableState } from "../../_design-system/components/States";
import { useToast } from "../../_design-system/components/Toast";
import { orgPath } from "../_lib/api-client";
import { Ltr, ListFooter } from "../_lib/centre-ui";
import { STAGE_FILTER_OPTIONS, classifyProblem, listQuery, newRequestBody, phaseStepsForStage, searchJourneys, selectableRepositories, stageLabelKey, validateNewRequest } from "../_lib/engineering-logic";
import type { JourneySummary, RepositoryLite } from "../_lib/engineering-logic";
import { useSession } from "../_lib/session";
import { formatDate } from "../_lib/i18n";
import type { Page } from "../_lib/types";
import { PageHeader, ProblemAlert, RequirePermission } from "../_lib/ui";
import { useAction } from "../_lib/use-action";
import { useAsync } from "../_lib/use-async";
import { useIdempotencyKey } from "../_lib/use-idem";
import { usePagedList } from "../_lib/use-paged-list";
import type { JourneyStep } from "../_journey/model";
import { STEP_STATE_KEYS } from "../_journey/model";
import { StagePill } from "../_journey/pills";
import "../_journey/journey.css";
import "./engineering.css";

const PAGE = 25;

function NewRequestDrawer({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { t, client, orgId, can } = useSession();
  const router = useRouter();
  const toast = useToast();
  const idem = useIdempotencyKey();
  const act = useAction();
  const [repo, setRepo] = useState("");
  const [title, setTitle] = useState("");
  const [text, setText] = useState("");
  const [touched, setTouched] = useState(false);
  const loadRepos = useCallback(() => client.get<{ items: RepositoryLite[] }>(orgPath(orgId as number, "/engineering/repositories")), [client, orgId]);
  const repos = useAsync(loadRepos, open && orgId !== null);
  const options = selectableRepositories(repos.data?.items ?? []);
  const errs = validateNewRequest({ repositoryId: repo, title, text });
  const show = (k: "title" | "text" | "repository") => (touched && errs.includes(k) ? t(`ENG_err${k === "title" ? "Title" : k === "text" ? "Text" : "Repo"}`) : undefined);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setTouched(true);
    if (errs.length > 0 || orgId === null) return;
    const body = newRequestBody({ repositoryId: repo, title, text });
    const res = await act.run(() => client.post<{ task_id: number }>(orgPath(orgId, "/engineering/requests"), { body, idempotencyKey: idem.keyFor(body) }));
    if (!res) return;
    idem.reset();
    toast.push("success", t("ENG_created"));
    setRepo(""); setTitle(""); setText(""); setTouched(false);
    onClose();
    if (res.task_id !== undefined) router.push(`/enterprise/engineering/${res.task_id}`);
  }

  const canCreate = can("tasks.create");
  return (
    <Drawer open={open} onClose={onClose} title={t("ENG_newTitle")} closeLabel={t("ui_closePanel")}
      footer={<>
        <Button onClick={onClose}>{t("cancel")}</Button>
        <Button variant="primary" type="submit" form="eng-new-form" loading={act.busy} disabled={!canCreate} title={canCreate ? undefined : "tasks.create"}>{act.busy ? t("ENG_submitting") : t("ENG_submit")}</Button>
      </>}>
      <p className="au-note">{t("ENG_newNote")}</p>
      <form id="eng-new-form" className="au-stack" onSubmit={(e) => void submit(e)} noValidate>
        <div className="au-field">
          <label htmlFor="eng-repo">{t("ENG_repo")}</label>
          <select id="eng-repo" className="au-select au-select--field" value={repo} onChange={(e) => setRepo(e.target.value)} required aria-invalid={show("repository") ? true : undefined}>
            <option value="">{t("ENG_repoPh")}</option>
            {options.map((r) => <option key={r.id} value={String(r.id)}>{r.name}</option>)}
          </select>
          {repos.status === "loading" && !repos.data && <span className="au-field-hint" role="status">{t("loading")}</span>}
          {repos.data && options.length === 0 && <span className="au-field-hint">{t("ENG_repoNone")}</span>}
          {show("repository") && <span className="au-field-error" role="alert">{show("repository")}</span>}
        </div>
        <ProblemAlert error={repos.error} onRetry={() => void repos.reload()} />
        <Input label={t("ENG_reqTitle")} hint={t("ENG_reqTitleHint")} value={title} onChange={(e) => setTitle(e.target.value)} maxLength={240} error={show("title")} required />
        <div className="au-field">
          <label htmlFor="eng-text">{t("ENG_reqText")}</label>
          <textarea id="eng-text" className="au-textarea eng-textarea" value={text} onChange={(e) => setText(e.target.value)} maxLength={8000} required
            aria-invalid={show("text") ? true : undefined} aria-describedby="eng-text-hint" />
          <span id="eng-text-hint" className="au-field-hint">{t("ENG_reqTextHint")}</span>
          {show("text") && <span className="au-field-error" role="alert">{show("text")}</span>}
        </div>
      </form>
      <ProblemAlert error={act.error} />
    </Drawer>
  );
}

/** Five-phase summary of a row. The bars are decorative: the sentence beside them says the same in text. */
function PhaseMini({ steps }: { steps: JourneyStep[] }) {
  const { t } = useSession();
  const at = steps.find((s) => s.state === "current" || s.state === "blocked" || s.state === "failed") ?? [...steps].reverse().find((s) => s.state === "done");
  return (
    <span>
      <ol className="jr-mini" aria-hidden="true">{steps.map((s) => <li key={s.id} className={`is-${s.state}`} />)}</ol>
      {at && <span className="jr-mini-text">{t(at.labelKey)}: {t(STEP_STATE_KEYS[at.state])}</span>}
    </span>
  );
}

function EngineeringList() {
  const { t, lang, client, orgId } = useSession();
  const [query, setQuery] = useState("");
  const [stage, setStage] = useState("");
  const [newOpen, setNewOpen] = useState(false);
  const fetchPage = useCallback(
    (cursor: string | null) => client.get<Page<JourneySummary>>(orgPath(orgId as number, "/engineering/tasks"), { query: listQuery(stage, cursor, PAGE) }),
    [client, orgId, stage],
  );
  const list = usePagedList<JourneySummary>(fetchPage, orgId !== null);
  const problem = list.error ? classifyProblem(list.error.status, list.error.code) : null;
  const shown = searchJourneys(list.items, query);

  return (
    <div className="eng-page">
      <PageHeader title={t("ENG_title")} description={t("ENG_subtitle")}>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => setNewOpen(true)}>{t("ENG_new")}</Button>
      </PageHeader>
      <p className="eng-guarantee"><Icon name="shield" size={16} />{t("ENG_ov_guarantee")}</p>

      <FilterBar label={t("ui_filters")}>
        <FilterSelect label={t("ENG_filterStage")} value={stage} onChange={setStage} allLabel={t("ENG_allStages")}
          options={STAGE_FILTER_OPTIONS.map((s) => ({ value: s, label: t(stageLabelKey(s)) }))} />
        <FilterSearch label={t("JR_eng_search")} value={query} onChange={setQuery} placeholder={t("ui_searchPh")} />
      </FilterBar>

      {problem === "unavailable" ? <UnavailableState title={t("ENG_unavailableTitle")}>{t("ENG_unavailableBody")}</UnavailableState>
        : <ProblemAlert error={list.error} onRetry={() => void list.reload()} />}
      {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
        : list.loaded && list.items.length === 0 ? <EmptyState icon="tasks" title={stage ? t("ENG_emptyFiltered") : t("ENG_emptyList")}
          action={stage ? <Button size="sm" onClick={() => setStage("")}>{t("ui_clear")}</Button> : undefined} />
        : list.loaded && shown.length === 0 ? <EmptyState icon="filter" title={t("JR_eng_noMatch")} action={<Button size="sm" onClick={() => setQuery("")}>{t("ui_clear")}</Button>} />
        : list.loaded && (
          <div className="au-table-wrap" role="region" aria-label={t("ENG_title")} tabIndex={0}>
            <table className="au-table au-table--stack">
              <caption className="au-sr-only">{t("ENG_title")}</caption>
              <thead><tr><th scope="col">{t("ENG_colTask")}</th><th scope="col">{t("ENG_colStage")}</th><th scope="col">{t("JR_journey")}</th><th scope="col">{t("ENG_colRepo")}</th><th scope="col">{t("ENG_colPlan")}</th><th scope="col">{t("ENG_colUpdated")}</th><th scope="col">{t("actions")}</th></tr></thead>
              <tbody>{shown.map((k) => (
                <tr key={k.task_id}>
                  <td><Link className="au-linkbtn" href={`/enterprise/engineering/${k.task_id}`}>{k.title}</Link> <Ltr mono>#{k.task_id}</Ltr></td>
                  <td><span className="au-cell-label">{t("ENG_colStage")}</span><StagePill stage={k.stage} /></td>
                  <td><span className="au-cell-label">{t("JR_journey")}</span><PhaseMini steps={phaseStepsForStage(k.stage)} /></td>
                  <td><span className="au-cell-label">{t("ENG_colRepo")}</span>{k.repository?.name ?? "\u2014"}</td>
                  <td><span className="au-cell-label">{t("ENG_colPlan")}</span>{k.plan_version != null ? <Ltr mono>v{k.plan_version}</Ltr> : "\u2014"}</td>
                  <td><span className="au-cell-label">{t("ENG_colUpdated")}</span>{formatDate(lang, k.updated_at)}</td>
                  <td><span className="au-cell-label">{t("actions")}</span><Link className="au-btn au-btn--sm au-btn--secondary" href={`/enterprise/engineering/${k.task_id}`}>{t("ENG_open")}</Link></td>
                </tr>))}
              </tbody>
            </table>
          </div>
        )}
      {list.items.length > 0 && <ListFooter shown={shown.length} total={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} />}

      <NewRequestDrawer open={newOpen} onClose={() => setNewOpen(false)} />
    </div>
  );
}

export default function EngineeringPage() {
  return <RequirePermission permission="tasks.read"><EngineeringList /></RequirePermission>;
}
