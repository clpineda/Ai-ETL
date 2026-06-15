import { FormEvent, RefObject, useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";

const API_URL = import.meta.env.VITE_ENGINE_URL ?? "http://127.0.0.1:8765";
const navItems = ["Dashboard", "Training Mode", "Settings"];
const DEFAULT_EXTRACT_RECIPE = {
  selected_sheet: "",
  remove_fully_empty_rows: true,
  trim_column_names: true,
  standardize_duplicate_column_names: true,
  preserve_original_values: true,
};
const DEFAULT_TRANSFORM_RECIPE = {
  rename_columns: {},
  remove_columns: [],
  remove_duplicates: { enabled: false, columns: [] },
  convert_dates: [],
  convert_numbers: [],
  fill_blanks: [],
  filters: [],
  calculated_columns: [],
};
const DEFAULT_LOAD_RECIPE = {
  select_columns: [],
  group_by: [],
  aggregations: [],
  sort: [],
  create_kpi_summary: true,
};

type SheetProfile = {
  name: string;
  row_count: number;
  column_count: number;
  columns: string[];
};

type FileProfile = {
  file_name: string;
  file_type: "xlsx" | "csv";
  row_count: number;
  column_count: number;
  sheet_names: string[];
  columns: string[];
  sheets: SheetProfile[];
};

type Project = {
  id: number;
  name: string;
  source_filename: string | null;
  status: string;
  profile: FileProfile | null;
  extract: ExtractSummary | null;
  transform: TransformResult | null;
  load: LoadResult | null;
  pipeline: PipelineStatus | null;
  training: TrainingSaved | null;
};

type TrainingStageProposal = {
  rules?: Record<string, unknown>;
  detected: Record<string, unknown>;
  warnings: string[];
  [key: string]: unknown;
};

type TrainingProposals = {
  extract: TrainingStageProposal;
  transform: TrainingStageProposal;
  load: TrainingStageProposal;
  files: Record<string, string>;
};

type TrainingSaved = {
  proposals: Pick<TrainingProposals, "extract" | "transform" | "load">;
  paths: Record<string, string>;
  saved: boolean;
};

type StageState = {
  status: "Pending" | "Running" | "Success" | "Failed";
  error: string | null;
};

type PipelineStatus = {
  running: boolean;
  started_at: string;
  finished_at: string | null;
  error: string | null;
  stages: Record<"extract" | "transform" | "load", StageState>;
};

type ExtractSummary = {
  selected_sheet: string;
  input_rows: number;
  output_rows: number;
  removed_empty_rows: number;
  columns: string[];
  output_file: string;
  recipe_file: string;
};

type ValidationMetrics = {
  row_count: number;
  column_count: number;
  blank_values: number;
  columns: string[];
};

type TransformSummary = {
  before: ValidationMetrics;
  after: ValidationMetrics;
  filtered_rows: number;
  duplicates_removed: number;
  output_file: string;
  recipe_file: string;
};

type TransformResult = {
  recipe: Record<string, unknown>;
  summary: TransformSummary;
};

type AggregationPerformed = {
  column: string;
  function: string;
  alias: string;
};

type LoadSummary = {
  source_rows: number;
  output_rows: number;
  grouped_columns: string[];
  aggregations_performed: AggregationPerformed[];
  output_columns: string[];
  kpi_summary_created: boolean;
  output_file: string;
  recipe_file: string;
};

type LoadResult = {
  recipe: Record<string, unknown>;
  summary: LoadSummary;
};

async function api<T>(path: string, options?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_URL}${path}`, options);
  } catch {
    throw new Error("The local ETL engine is not running on port 8765.");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.detail ?? `Request failed (${response.status})`);
  }
  return response.json() as Promise<T>;
}

function App() {
  const [activeView, setActiveView] = useState<"Dashboard" | "Training Mode" | "Settings">("Dashboard");
  const [projects, setProjects] = useState<Project[]>([]);
  const [selected, setSelected] = useState<Project | null>(null);
  const [projectName, setProjectName] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [importing, setImporting] = useState(false);
  const [extracting, setExtracting] = useState(false);
  const [transforming, setTransforming] = useState(false);
  const [loadingOutput, setLoadingOutput] = useState(false);
  const [refreshingPipeline, setRefreshingPipeline] = useState(false);
  const [pipelineStatus, setPipelineStatus] = useState<PipelineStatus | null>(null);
  const [selectedSheet, setSelectedSheet] = useState("");
  const [extractRecipeText, setExtractRecipeText] = useState(JSON.stringify(DEFAULT_EXTRACT_RECIPE, null, 2));
  const [recipeText, setRecipeText] = useState(JSON.stringify(DEFAULT_TRANSFORM_RECIPE, null, 2));
  const [recipeError, setRecipeError] = useState<string | null>(null);
  const [loadRecipeText, setLoadRecipeText] = useState(JSON.stringify(DEFAULT_LOAD_RECIPE, null, 2));
  const [loadRecipeError, setLoadRecipeError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [safetyMessage, setSafetyMessage] = useState<string | null>(null);
  const [recipeTab, setRecipeTab] = useState<"extract" | "transform" | "load">("extract");
  const [logLines, setLogLines] = useState<string[]>([]);
  const [logsLoading, setLogsLoading] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);

  useEffect(() => {
    api<Project[]>("/projects")
      .then((items) => {
        setProjects(items);
        setSelected(items[0] ?? null);
      })
      .catch((reason: Error) => setError(reason.message))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    const trainedExtract = selected?.training?.proposals.extract;
    const trainedTransform = selected?.training?.proposals.transform.rules;
    const trainedLoad = selected?.training?.proposals.load.rules;
    const nextSheet = selected?.extract?.selected_sheet ?? (typeof trainedExtract?.selected_sheet === "string" ? trainedExtract.selected_sheet : null) ?? selected?.profile?.sheet_names[0] ?? "";
    setSelectedSheet(nextSheet);
    setExtractRecipeText(JSON.stringify({ ...DEFAULT_EXTRACT_RECIPE, selected_sheet: nextSheet }, null, 2));
    setRecipeText(JSON.stringify(selected?.transform?.recipe ?? trainedTransform ?? DEFAULT_TRANSFORM_RECIPE, null, 2));
    setRecipeError(null);
    setLoadRecipeText(JSON.stringify(selected?.load?.recipe ?? trainedLoad ?? DEFAULT_LOAD_RECIPE, null, 2));
    setLoadRecipeError(null);
    setPipelineStatus(selected?.pipeline ?? null);
    setLogLines([]);
    if (selected) void loadLogs(selected.id);
    if (selected?.pipeline?.running) {
      setRefreshingPipeline(true);
      void pollPipeline(selected.id)
        .catch((reason: Error) => setError(reason.message))
        .finally(() => setRefreshingPipeline(false));
    }
  }, [selected]);

  async function createProject(event: FormEvent) {
    event.preventDefault();
    if (!projectName.trim()) return;
    setCreating(true);
    setError(null);
    try {
      const created = await api<Project>("/projects", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: projectName }),
      });
      setProjects((current) => [created, ...current]);
      setSelected(created);
      setProjectName("");
      setFile(null);
      if (fileInput.current) fileInput.current.value = "";
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not create project");
    } finally {
      setCreating(false);
    }
  }

  async function importFile(event: FormEvent) {
    event.preventDefault();
    if (!selected || !file) return;
    setImporting(true);
    setError(null);
    const form = new FormData();
    form.append("file", file);
    try {
      const updated = await api<Project>(`/projects/${selected.id}/profile`, {
        method: "POST",
        body: form,
      });
      setSelected(updated);
      setProjects((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      setFile(null);
      if (fileInput.current) fileInput.current.value = "";
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not import file");
    } finally {
      setImporting(false);
    }
  }

  async function runExtract() {
    if (!selected) return;
    let sheetName = selectedSheet;
    try {
      const recipe = parseRecipe(extractRecipeText);
      if (typeof recipe.selected_sheet !== "string" || !recipe.selected_sheet) throw new Error("Extract recipe requires a selected_sheet value.");
      sheetName = recipe.selected_sheet;
      setSelectedSheet(sheetName);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Invalid Extract recipe");
      return;
    }
    setExtracting(true);
    setError(null);
    try {
      const updated = await api<Project>(`/projects/${selected.id}/extract`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sheet_name: sheetName }),
      });
      setSelected(updated);
      setProjects((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      void loadLogs(updated.id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not run Extract");
    } finally {
      setExtracting(false);
    }
  }

  async function runTransform() {
    if (!selected?.extract) return;
    let recipe: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(recipeText);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("Recipe must be a JSON object.");
      }
      recipe = parsed as Record<string, unknown>;
    } catch (reason) {
      setRecipeError(reason instanceof Error ? `Invalid JSON: ${reason.message}` : "Invalid JSON recipe");
      return;
    }

    setTransforming(true);
    setRecipeError(null);
    try {
      const updated = await api<Project>(`/projects/${selected.id}/transform`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ recipe }),
      });
      setSelected(updated);
      setProjects((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      void loadLogs(updated.id);
    } catch (reason) {
      setRecipeError(reason instanceof Error ? reason.message : "Could not run Transform");
    } finally {
      setTransforming(false);
    }
  }

  async function runLoad() {
    if (!selected?.transform) return;
    let recipe: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(loadRecipeText);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("Recipe must be a JSON object.");
      }
      recipe = parsed as Record<string, unknown>;
    } catch (reason) {
      setLoadRecipeError(reason instanceof Error ? `Invalid JSON: ${reason.message}` : "Invalid JSON recipe");
      return;
    }

    setLoadingOutput(true);
    setLoadRecipeError(null);
    try {
      const updated = await api<Project>(`/projects/${selected.id}/load`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ recipe }),
      });
      setSelected(updated);
      setProjects((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      void loadLogs(updated.id);
    } catch (reason) {
      setLoadRecipeError(reason instanceof Error ? reason.message : "Could not run Load");
    } finally {
      setLoadingOutput(false);
    }
  }

  async function refreshPipeline() {
    if (!selected?.source_filename) return;
    let extractRecipe: Record<string, unknown>;
    let transformRecipe: Record<string, unknown>;
    let loadRecipe: Record<string, unknown>;
    try {
      extractRecipe = parseRecipe(extractRecipeText);
      if (typeof extractRecipe.selected_sheet !== "string" || !extractRecipe.selected_sheet) {
        throw new Error("Extract recipe requires a selected_sheet value.");
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Invalid Extract recipe");
      return;
    }
    try {
      transformRecipe = parseRecipe(recipeText);
    } catch (reason) {
      setRecipeError(reason instanceof Error ? reason.message : "Invalid Transform recipe");
      return;
    }
    try {
      loadRecipe = parseRecipe(loadRecipeText);
    } catch (reason) {
      setLoadRecipeError(reason instanceof Error ? reason.message : "Invalid Load recipe");
      return;
    }

    setRefreshingPipeline(true);
    setRecipeError(null);
    setLoadRecipeError(null);
    setError(null);
    try {
      const started = await api<{ pipeline: PipelineStatus }>(`/projects/${selected.id}/pipeline`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sheet_name: extractRecipe.selected_sheet,
          transform_recipe: transformRecipe,
          load_recipe: loadRecipe,
        }),
      });
      setPipelineStatus(started.pipeline);
      await pollPipeline(selected.id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not refresh pipeline");
    } finally {
      setRefreshingPipeline(false);
    }
  }

  async function pollPipeline(projectId: number) {
    for (;;) {
      await new Promise((resolve) => window.setTimeout(resolve, 350));
      const response = await api<{ pipeline: PipelineStatus; project: Project }>(`/projects/${projectId}/pipeline`);
      setPipelineStatus(response.pipeline);
      if (!response.pipeline.running) {
        setSelected(response.project);
        setProjects((current) => current.map((item) => item.id === projectId ? response.project : item));
        if (response.pipeline.error) setError(response.pipeline.error);
        void loadLogs(projectId);
        return;
      }
    }
  }

  async function openOutputFolder() {
    if (!selected) return;
    setError(null);
    try {
      const { path } = await api<{ path: string }>(`/projects/${selected.id}/output-folder`);
      try {
        await invoke("open_output_folder", { path });
      } catch {
        await api(`/projects/${selected.id}/open-output-folder`, { method: "POST" });
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not open output folder");
    }
  }

  async function undoLastRecipeChange() {
    if (!selected) return;
    setError(null);
    setSafetyMessage(null);
    try {
      const response = await api<{ restored: { stage: string; restored_file: string }; recipe: Record<string, unknown> }>(`/projects/${selected.id}/recipes/undo`, { method: "POST" });
      if (response.restored.stage === "transform") {
        setRecipeText(JSON.stringify(response.recipe, null, 2));
        setRecipeError(null);
      } else if (response.restored.stage === "load") {
        setLoadRecipeText(JSON.stringify(response.recipe, null, 2));
        setLoadRecipeError(null);
      } else if (response.restored.stage === "extract" && typeof response.recipe.selected_sheet === "string") {
        setSelectedSheet(response.recipe.selected_sheet);
        setExtractRecipeText(JSON.stringify({ ...DEFAULT_EXTRACT_RECIPE, ...response.recipe }, null, 2));
      }
      setSafetyMessage(`Restored ${response.restored.restored_file}. Review it before running the pipeline.`);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not undo recipe change");
    }
  }

  async function exportProjectLogs() {
    if (!selected) return;
    setError(null);
    setSafetyMessage(null);
    try {
      const exported = await api<{ file: string; folder: string }>(`/projects/${selected.id}/logs/export`, { method: "POST" });
      try {
        await invoke("open_output_folder", { path: exported.folder });
      } catch {
        await api(`/projects/${selected.id}/open-output-folder`, { method: "POST" });
      }
      setSafetyMessage(`Logs exported to ${exported.file}`);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not export logs");
    }
  }

  async function loadLogs(projectId = selected?.id) {
    if (!projectId) return;
    setLogsLoading(true);
    try {
      const response = await api<{ lines: string[] }>(`/projects/${projectId}/logs`);
      setLogLines(response.lines);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not load project logs");
    } finally {
      setLogsLoading(false);
    }
  }

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">OE</div>
          <div><strong>Offline ETL</strong><span>Agent</span></div>
        </div>
        <nav aria-label="Primary navigation">
          {navItems.map((item) => (
            <button
              className={activeView === item ? "nav-item active" : "nav-item"}
              key={item}
              onClick={() => { if (item === "Dashboard" || item === "Training Mode" || item === "Settings") setActiveView(item); }}
            >
              <span className="nav-dot" />{item}
            </button>
          ))}
        </nav>
        <div className="project-list">
          <p className="sidebar-label">Projects</p>
          {projects.map((project) => (
            <button
              className={selected?.id === project.id ? "project-link selected" : "project-link"}
              key={project.id}
              onClick={() => { setSelected(project); setError(null); }}
            >
              <span>{project.name.slice(0, 1).toUpperCase()}</span>
              <div><strong>{project.name}</strong><small>{project.source_filename ?? "No raw file"}</small></div>
            </button>
          ))}
        </div>
        <div className="offline-badge"><span />Local and offline</div>
      </aside>

      {activeView === "Training Mode" ? <TrainingMode
        project={selected}
        onProjectUpdate={(updated) => {
          setSelected(updated);
          setProjects((current) => current.map((item) => item.id === updated.id ? updated : item));
        }}
      /> : activeView === "Settings" ? <SettingsView /> : <main className="dashboard">
        <header>
          <div><p className="eyebrow">Workspace</p><h1>{selected?.name ?? "Dashboard"}</h1></div>
          <div className="engine-state">Engine: {loading ? "checking" : error?.includes("not running") ? "offline" : "connected"}</div>
        </header>

        {error && <div className="error-banner" role="alert">{error}</div>}
        {safetyMessage && <div className="success-banner safety-message">{safetyMessage}</div>}

        {!selected ? <section className="onboarding-card">
          <div><p className="eyebrow">Get started</p><h2>Create your first ETL project</h2><p>Give this workflow a name. All files and recipes stay on this computer.</p></div>
          <form onSubmit={createProject}>
            <label htmlFor="project-name">Project name</label>
            <div className="input-row">
              <input id="project-name" value={projectName} onChange={(event) => setProjectName(event.target.value)} placeholder="Monthly Sales" maxLength={80} />
              <button className="primary-button" disabled={creating || !projectName.trim()}>{creating ? "Creating..." : "Create Project"}</button>
            </div>
          </form>
        </section> : <>
          <section className="project-hero">
            <div>
              <p className="eyebrow">Current project</p>
              <h2>{selected.name}</h2>
              <p>{selected.source_filename ? `${selected.source_filename} is ready for local processing.` : "Import one Excel or CSV file to begin."}</p>
            </div>
            <div className="hero-actions">
              <button className="secondary-button" type="button" onClick={openOutputFolder}>Open Output Folder</button>
              <form className="quick-create" onSubmit={createProject}>
                <input aria-label="New project name" value={projectName} onChange={(event) => setProjectName(event.target.value)} placeholder="New project name" maxLength={80} />
                <button className="secondary-button" disabled={creating || !projectName.trim()}>{creating ? "Creating..." : "Create New"}</button>
              </form>
            </div>
          </section>

          <StageCards
            project={selected}
            file={file}
            fileInput={fileInput}
            importing={importing}
            extracting={extracting}
            transforming={transforming}
            loadingOutput={loadingOutput}
            selectedSheet={selectedSheet}
            onSheetChange={(sheet) => {
              setSelectedSheet(sheet);
              setExtractRecipeText(JSON.stringify({ ...DEFAULT_EXTRACT_RECIPE, selected_sheet: sheet }, null, 2));
            }}
            onFileChange={setFile}
            onImport={importFile}
            onExtract={runExtract}
            onTransform={runTransform}
            onLoad={runLoad}
          />
          {selected.profile && <SourceSummary profile={selected.profile} />}

          <PipelineCard
            status={pipelineStatus}
            running={refreshingPipeline || Boolean(pipelineStatus?.running)}
            canOpen={true}
            canRefresh={Boolean(selected.source_filename)}
            onRefresh={refreshPipeline}
            onOpen={openOutputFolder}
            onUndo={undoLastRecipeChange}
            onExportLogs={exportProjectLogs}
          />

          <RecipeWorkspace
            tab={recipeTab}
            project={selected}
            extractText={extractRecipeText}
            transformText={recipeText}
            loadText={loadRecipeText}
            extractError={null}
            transformError={recipeError}
            loadError={loadRecipeError}
            running={extracting || transforming || loadingOutput}
            onTabChange={setRecipeTab}
            onExtractChange={setExtractRecipeText}
            onTransformChange={(value) => { setRecipeText(value); setRecipeError(null); }}
            onLoadChange={(value) => { setLoadRecipeText(value); setLoadRecipeError(null); }}
            onRun={recipeTab === "extract" ? runExtract : recipeTab === "transform" ? runTransform : runLoad}
          />

          <section className="support-grid">
            <AssistantPanel
              project={selected}
              transformRecipeText={recipeText}
              loadRecipeText={loadRecipeText}
              onApprove={(stage, recipe) => {
                if (stage === "transform") {
                  setRecipeText(JSON.stringify(recipe, null, 2));
                  setRecipeError(null);
                  setRecipeTab("transform");
                } else {
                  setLoadRecipeText(JSON.stringify(recipe, null, 2));
                  setLoadRecipeError(null);
                  setRecipeTab("load");
                }
              }}
            />
            <LogsPanel lines={logLines} loading={logsLoading} onRefresh={() => loadLogs()} onExport={exportProjectLogs} />
          </section>
        </>}
      </main>}
    </div>
  );
}

type StageCardsProps = {
  project: Project;
  file: File | null;
  fileInput: RefObject<HTMLInputElement>;
  importing: boolean;
  extracting: boolean;
  transforming: boolean;
  loadingOutput: boolean;
  selectedSheet: string;
  onSheetChange: (sheet: string) => void;
  onFileChange: (file: File | null) => void;
  onImport: (event: FormEvent) => Promise<void>;
  onExtract: () => void;
  onTransform: () => void;
  onLoad: () => void;
};

function StageCards({ project, file, fileInput, importing, extracting, transforming, loadingOutput, selectedSheet, onSheetChange, onFileChange, onImport, onExtract, onTransform, onLoad }: StageCardsProps) {
  const stages = [
    { name: "Raw", ready: Boolean(project.profile), detail: project.profile ? `${project.profile.row_count.toLocaleString()} rows / ${project.profile.column_count} columns` : "Import a source file" },
    { name: "Extract", ready: Boolean(project.extract), detail: project.extract ? `${project.extract.output_rows.toLocaleString()} clean rows` : "Clean source structure" },
    { name: "Transform", ready: Boolean(project.transform), detail: project.transform ? `${project.transform.summary.after.row_count.toLocaleString()} transformed rows` : "Apply business rules" },
    { name: "Load", ready: Boolean(project.load), detail: project.load ? `${project.load.summary.output_rows.toLocaleString()} analysis-ready rows` : "Build final workbook" },
  ];
  return (
    <section className="stage-grid" aria-label="Pipeline stages">
      {stages.map((stage, index) => <article className={stage.ready ? "stage-card complete" : "stage-card"} key={stage.name}>
        <div className="stage-card-heading"><span>{index + 1}</span><small>{stage.ready ? "Complete" : index === 0 || stages[index - 1].ready ? "Ready" : "Waiting"}</small></div>
        <h3>{stage.name}</h3>
        <p>{stage.detail}</p>
        {stage.name === "Raw" && !project.profile && <form onSubmit={onImport}>
          <input ref={fileInput} id="raw-file" className="visually-hidden" type="file" accept=".xlsx,.csv" onChange={(event) => onFileChange(event.target.files?.[0] ?? null)} />
          <label className="stage-file-button" htmlFor="raw-file">{file?.name ?? "Import Raw"}</label>
          {file && <button className="primary-button" disabled={importing}>{importing ? "Importing..." : "Import Raw"}</button>}
        </form>}
        {stage.name === "Raw" && project.profile && <div className="raw-locked">Read-only source</div>}
        {stage.name === "Extract" && <div className="stage-action-group">
          <select aria-label="Source sheet" value={selectedSheet} onChange={(event) => onSheetChange(event.target.value)} disabled={!project.profile || extracting}>
            {project.profile?.sheet_names.map((sheet) => <option key={sheet}>{sheet}</option>)}
          </select>
          <button className="primary-button" type="button" onClick={onExtract} disabled={!project.profile || extracting}>{extracting ? "Running..." : "Run Extract"}</button>
        </div>}
        {stage.name === "Transform" && <button className="primary-button stage-run" type="button" onClick={onTransform} disabled={!project.extract || transforming}>{transforming ? "Running..." : "Run Transform"}</button>}
        {stage.name === "Load" && <button className="primary-button stage-run" type="button" onClick={onLoad} disabled={!project.transform || loadingOutput}>{loadingOutput ? "Running..." : "Run Load"}</button>}
      </article>)}
    </section>
  );
}

function SourceSummary({ profile }: { profile: FileProfile }) {
  return <details className="source-summary">
    <summary><span>Raw file profile</span><strong>{profile.file_name}</strong><small>{profile.row_count.toLocaleString()} rows / {profile.column_count} columns / {profile.sheet_names.length} sheets</small></summary>
    <div className="source-summary-content">
      <div><h3>Sheets</h3><div className="chips">{profile.sheet_names.map((sheet) => <span key={sheet}>{sheet}</span>)}</div></div>
      <div><h3>Detected columns</h3><div className="chips columns">{profile.columns.map((column, index) => <span key={`${column}-${index}`}>{column}</span>)}</div></div>
    </div>
  </details>;
}

type RecipeWorkspaceProps = {
  tab: "extract" | "transform" | "load";
  project: Project;
  extractText: string;
  transformText: string;
  loadText: string;
  extractError: string | null;
  transformError: string | null;
  loadError: string | null;
  running: boolean;
  onTabChange: (tab: "extract" | "transform" | "load") => void;
  onExtractChange: (value: string) => void;
  onTransformChange: (value: string) => void;
  onLoadChange: (value: string) => void;
  onRun: () => void;
};

function RecipeWorkspace(props: RecipeWorkspaceProps) {
  const content = props.tab === "extract" ? props.extractText : props.tab === "transform" ? props.transformText : props.loadText;
  const error = props.tab === "extract" ? props.extractError : props.tab === "transform" ? props.transformError : props.loadError;
  const onChange = props.tab === "extract" ? props.onExtractChange : props.tab === "transform" ? props.onTransformChange : props.onLoadChange;
  const canRun = props.tab === "extract" ? Boolean(props.project.profile) : props.tab === "transform" ? Boolean(props.project.extract) : Boolean(props.project.transform);
  return (
    <section className="recipe-workspace">
      <div className="section-heading">
        <div><p className="eyebrow">Rules</p><h2>Recipe Editor</h2><p>Review the JSON instructions for each stage before you run it.</p></div>
        <button className="primary-button" type="button" onClick={props.onRun} disabled={!canRun || props.running}>Run {titleCase(props.tab)}</button>
      </div>
      <div className="recipe-tabs" role="tablist">
        {(["extract", "transform", "load"] as const).map((tab) => <button type="button" role="tab" aria-selected={props.tab === tab} className={props.tab === tab ? "active" : ""} onClick={() => props.onTabChange(tab)} key={tab}>{titleCase(tab)} Recipe</button>)}
      </div>
      <textarea aria-label={`${titleCase(props.tab)} recipe JSON`} value={content} onChange={(event) => onChange(event.target.value)} spellCheck={false} disabled={props.running} />
      <div className="recipe-footer"><span>{props.tab}_recipe.json</span><span>Changes are validated locally when the stage runs.</span></div>
      {error && <div className="recipe-error" role="alert">{error}</div>}
      {props.tab === "extract" && props.project.extract && <ExtractValidation summary={props.project.extract} />}
      {props.tab === "transform" && props.project.transform && <TransformValidation summary={props.project.transform.summary} />}
      {props.tab === "load" && props.project.load && <LoadValidation summary={props.project.load.summary} />}
    </section>
  );
}

function ExtractValidation({ summary }: { summary: ExtractSummary }) {
  return <div className="compact-validation">
    <div><strong>{summary.input_rows.toLocaleString()}</strong><span>Input rows</span></div>
    <div><strong>{summary.output_rows.toLocaleString()}</strong><span>Output rows</span></div>
    <div><strong>{summary.removed_empty_rows.toLocaleString()}</strong><span>Empty rows removed</span></div>
    <p>{summary.columns.join(", ")}</p>
  </div>;
}

function LogsPanel({ lines, loading, onRefresh, onExport }: { lines: string[]; loading: boolean; onRefresh: () => void; onExport: () => void }) {
  return <section className="logs-panel">
    <div className="section-heading compact">
      <div><p className="eyebrow">Activity</p><h2>Pipeline Logs</h2><p>The latest 200 local log entries.</p></div>
      <div><button className="secondary-button" type="button" onClick={onRefresh} disabled={loading}>{loading ? "Loading..." : "Refresh"}</button><button className="secondary-button" type="button" onClick={onExport}>Export Logs</button></div>
    </div>
    <pre className="log-viewer">{lines.length ? lines.join("\n") : "No pipeline activity yet. Refresh the pipeline to create logs."}</pre>
  </section>;
}

function titleCase(value: string) {
  return value.charAt(0).toUpperCase() + value.slice(1);
}

type AssistantProposal = {
  recipe: Record<string, unknown>;
  summary: string;
  stage: "transform" | "load";
  model: string;
  context_summary: { column_count: number; row_count: number; sample_rows_sent: number };
};

function AssistantPanel({ project, transformRecipeText, loadRecipeText, onApprove }: {
  project: Project;
  transformRecipeText: string;
  loadRecipeText: string;
  onApprove: (stage: "transform" | "load", recipe: Record<string, unknown>) => void;
}) {
  const [stage, setStage] = useState<"transform" | "load">("transform");
  const [instruction, setInstruction] = useState("");
  const [asking, setAsking] = useState(false);
  const [proposal, setProposal] = useState<AssistantProposal | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [approved, setApproved] = useState(false);

  async function ask(event: FormEvent) {
    event.preventDefault();
    if (!instruction.trim()) return;
    let currentRecipe: Record<string, unknown>;
    try {
      currentRecipe = parseRecipe(stage === "transform" ? transformRecipeText : loadRecipeText);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Current recipe is invalid JSON");
      return;
    }
    setAsking(true);
    setError(null);
    setProposal(null);
    setApproved(false);
    try {
      const response = await api<{ proposal: AssistantProposal }>(`/projects/${project.id}/assistant/propose`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ stage, task_instruction: instruction, current_recipe: currentRecipe }),
      });
      setProposal(response.proposal);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Local AI request failed");
    } finally {
      setAsking(false);
    }
  }

  return <section className="assistant-panel">
    <div className="assistant-heading">
      <div><p className="eyebrow">Local AI assistant</p><h2>Recipe chat</h2><p>Only schema, row count, up to 20 sample rows, and the current recipe are sent to local Ollama.</p></div>
      <span className="local-pill">127.0.0.1 only</span>
    </div>
    <form className="assistant-form" onSubmit={ask}>
      <select value={stage} onChange={(event) => { setStage(event.target.value as "transform" | "load"); setProposal(null); setApproved(false); }}>
        <option value="transform">Transform recipe</option>
        <option value="load">Load recipe</option>
      </select>
      <textarea value={instruction} onChange={(event) => setInstruction(event.target.value)} placeholder="Example: Group sales by Region and calculate total Revenue." maxLength={4000} />
      <button className="primary-button" disabled={asking || !instruction.trim()}>{asking ? "Asking local model..." : "Propose JSON Changes"}</button>
    </form>
    {error && <div className="recipe-error" role="alert">{error}</div>}
    {proposal && <div className="assistant-proposal">
      <div className="proposal-meta"><strong>{proposal.model}</strong><span>{proposal.context_summary.row_count} rows described, {proposal.context_summary.sample_rows_sent} sampled</span></div>
      <p>{proposal.summary}</p>
      <pre>{JSON.stringify(proposal.recipe, null, 2)}</pre>
      <div className="proposal-actions">
        <span>{approved ? "Approved and copied to the recipe editor. Run the stage to save it." : "Review required. Nothing has been applied yet."}</span>
        <button className="primary-button" type="button" disabled={approved} onClick={() => { onApprove(proposal.stage, proposal.recipe); setApproved(true); }}>Approve Recipe Changes</button>
      </div>
    </div>}
  </section>;
}

function SettingsView() {
  const [model, setModel] = useState("qwen2.5-coder:7b");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    api<{ ollama_model: string }>("/settings")
      .then((settings) => setModel(settings.ollama_model))
      .catch((reason: Error) => setMessage(reason.message))
      .finally(() => setLoading(false));
  }, []);

  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true);
    setMessage(null);
    try {
      const settings = await api<{ ollama_model: string }>("/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ollama_model: model }),
      });
      setModel(settings.ollama_model);
      setMessage("Ollama model setting saved locally.");
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : "Could not save settings");
    } finally {
      setSaving(false);
    }
  }

  return <main className="dashboard settings-view">
    <header><div><p className="eyebrow">Local configuration</p><h1>Settings</h1></div></header>
    <form className="settings-card" onSubmit={save}>
      <p className="eyebrow">Ollama</p>
      <h2>Local model</h2>
      <p>The assistant connects only to <code>http://127.0.0.1:11434</code>. Models are managed by your local Ollama installation.</p>
      <label htmlFor="ollama-model">Model name</label>
      <div className="input-row">
        <input id="ollama-model" value={model} onChange={(event) => setModel(event.target.value)} disabled={loading || saving} />
        <button className="primary-button" disabled={loading || saving || !model.trim()}>{saving ? "Saving..." : "Save"}</button>
      </div>
      {message && <div className={message.includes("saved") ? "success-banner" : "recipe-error"}>{message}</div>}
    </form>
  </main>;
}

function TrainingMode({ project, onProjectUpdate }: { project: Project | null; onProjectUpdate: (project: Project) => void }) {
  const [files, setFiles] = useState<Record<string, File | null>>({ raw: null, extract: null, transform: null, load: null });
  const [analyzing, setAnalyzing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [proposals, setProposals] = useState<TrainingProposals | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>({ extract: "", transform: "", load: "" });
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    setProposals(null);
    setDrafts({ extract: "", transform: "", load: "" });
    setFiles({ raw: null, extract: null, transform: null, load: null });
    setSaved(false);
    setError(null);
  }, [project?.id]);

  async function analyze(event: FormEvent) {
    event.preventDefault();
    if (!project || Object.values(files).some((value) => !value)) return;
    const form = new FormData();
    for (const stage of ["raw", "extract", "transform", "load"]) form.append(stage, files[stage]!);
    setAnalyzing(true);
    setError(null);
    setSaved(false);
    try {
      const response = await api<{ proposals: TrainingProposals }>(`/projects/${project.id}/training/analyze`, { method: "POST", body: form });
      setProposals(response.proposals);
      setDrafts({
        extract: JSON.stringify(response.proposals.extract, null, 2),
        transform: JSON.stringify(response.proposals.transform, null, 2),
        load: JSON.stringify(response.proposals.load, null, 2),
      });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not analyze training samples");
    } finally {
      setAnalyzing(false);
    }
  }

  async function saveReviewed() {
    if (!project) return;
    let reviewed: Record<string, Record<string, unknown>>;
    try {
      reviewed = {
        extract: parseRecipe(drafts.extract),
        transform: parseRecipe(drafts.transform),
        load: parseRecipe(drafts.load),
      };
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "A reviewed recipe contains invalid JSON");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const updated = await api<Project>(`/projects/${project.id}/training/save`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(reviewed),
      });
      onProjectUpdate(updated);
      setSaved(true);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not save reviewed recipes");
    } finally {
      setSaving(false);
    }
  }

  return <main className="dashboard training-view">
    <header>
      <div><p className="eyebrow">Deterministic learning</p><h1>Training Mode</h1></div>
      <div className="engine-state">No AI or cloud services</div>
    </header>
    {error && <div className="error-banner" role="alert">{error}</div>}
    {!project ? <section className="empty-state"><h2>Select a project</h2><p>Training proposals are saved to a local project.</p></section> : <>
      <form className="training-upload" onSubmit={analyze}>
        <div className="training-intro">
          <p className="eyebrow">Sample pipeline</p>
          <h2>Teach from completed workbooks</h2>
          <p>Provide one example from each stage. Analysis compares workbook structure and values using deterministic rules.</p>
        </div>
        <div className="sample-grid">
          {(["raw", "extract", "transform", "load"] as const).map((stage) => <label className="sample-file" key={stage}>
            <span>{stage}</span>
            <strong>{files[stage]?.name ?? `${stage[0].toUpperCase()}${stage.slice(1)}.xlsx`}</strong>
            <small>{files[stage] ? "Ready to compare" : "Choose sample workbook"}</small>
            <input type="file" accept=".xlsx" onChange={(event) => setFiles((current) => ({ ...current, [stage]: event.target.files?.[0] ?? null }))} />
          </label>)}
        </div>
        <button className="primary-button" disabled={analyzing || Object.values(files).some((value) => !value)}>{analyzing ? "Comparing samples..." : "Analyze Samples"}</button>
      </form>

      {proposals && <section className="training-results">
        <div className="training-results-heading">
          <div><p className="eyebrow">Review required</p><h2>Proposed recipes</h2><p>Review and edit each JSON proposal before saving it to the project.</p></div>
          <button className="primary-button" type="button" onClick={saveReviewed} disabled={saving}>{saving ? "Saving..." : "Save Reviewed Recipes"}</button>
        </div>
        {saved && <div className="success-banner">Reviewed recipes saved under <code>training/recipes/</code>.</div>}
        <div className="training-recipe-grid">
          {(["extract", "transform", "load"] as const).map((stage) => <div className="training-recipe" key={stage}>
            <div className="editor-title"><label htmlFor={`training-${stage}`}>{stage} proposal</label><span>{stage}_recipe.json</span></div>
            <textarea id={`training-${stage}`} value={drafts[stage]} onChange={(event) => { setDrafts((current) => ({ ...current, [stage]: event.target.value })); setSaved(false); }} spellCheck={false} />
            <DetectionSummary proposal={proposals[stage]} />
          </div>)}
        </div>
      </section>}
    </>}
  </main>;
}

function DetectionSummary({ proposal }: { proposal: TrainingStageProposal }) {
  return <div className="detection-summary">
    <strong>Detected</strong>
    <pre>{JSON.stringify(proposal.detected, null, 2)}</pre>
    {proposal.warnings.length > 0 && <div className="training-warnings">{proposal.warnings.map((warning) => <p key={warning}>{warning}</p>)}</div>}
  </div>;
}

function parseRecipe(text: string): Record<string, unknown> {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch (reason) {
    throw new Error(reason instanceof Error ? `Invalid JSON: ${reason.message}` : "Invalid JSON recipe");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("Recipe must be a JSON object.");
  }
  return parsed as Record<string, unknown>;
}

type PipelineCardProps = {
  status: PipelineStatus | null;
  running: boolean;
  canOpen: boolean;
  canRefresh: boolean;
  onRefresh: () => void;
  onOpen: () => void;
  onUndo: () => void;
  onExportLogs: () => void;
};

function PipelineCard({ status, running, canOpen, canRefresh, onRefresh, onOpen, onUndo, onExportLogs }: PipelineCardProps) {
  const stages = (["extract", "transform", "load"] as const).map((stage) => ({
    name: stage,
    state: status?.stages[stage] ?? { status: "Pending" as const, error: null },
  }));
  return (
    <section className="pipeline-runner">
      <div className="pipeline-runner-heading">
        <div>
          <p className="eyebrow">Full pipeline</p>
          <h2>Refresh Pipeline</h2>
          <p>Run Extract, Transform, and Load in order using the current recipes.</p>
        </div>
        <div className="pipeline-buttons">
          <button className="secondary-button" type="button" onClick={onUndo} disabled={running}>Undo Last Recipe Change</button>
          <button className="secondary-button" type="button" onClick={onExportLogs} disabled={running}>Export Logs</button>
          <button className="secondary-button" type="button" onClick={onOpen} disabled={!canOpen || running}>Open Output Folder</button>
          <button className="primary-button" type="button" onClick={onRefresh} disabled={running || !canRefresh}>{running ? "Refreshing..." : "Refresh Pipeline"}</button>
        </div>
      </div>
      <div className="stage-statuses">
        {stages.map(({ name, state }, index) => <div className={`stage-status ${state.status.toLowerCase()}`} key={name}>
          <span className="stage-number">{index + 1}</span>
          <div><strong>{name}</strong><small>{state.status}</small>{state.error && <em>{state.error}</em>}</div>
        </div>)}
      </div>
      {status?.finished_at && <p className="pipeline-time">Last run finished {new Date(status.finished_at).toLocaleString()}</p>}
    </section>
  );
}

type LoadCardProps = {
  recipeText: string;
  recipeError: string | null;
  result: LoadResult | null;
  running: boolean;
  onRecipeChange: (value: string) => void;
  onRun: () => void;
};

function LoadCard({ recipeText, recipeError, result, running, onRecipeChange, onRun }: LoadCardProps) {
  return (
    <section className="profile-card load-card">
      <div className="transform-heading">
        <div>
          <p className="eyebrow">Pipeline stage 3</p>
          <h2>Load</h2>
          <p className="muted">Create a sorted, analysis-ready Excel table and optional KPI summary from Transform.xlsx.</p>
        </div>
        <button className="primary-button" type="button" onClick={onRun} disabled={running}>
          {running ? "Running Load..." : result ? "Run Load again" : "Run Load"}
        </button>
      </div>

      <div className="recipe-editor load-editor">
        <div className="editor-title">
          <label htmlFor="load-recipe">Load Recipe</label>
          <span>load_recipe.json</span>
        </div>
        <textarea
          id="load-recipe"
          value={recipeText}
          onChange={(event) => onRecipeChange(event.target.value)}
          spellCheck={false}
          disabled={running}
        />
        <p className="recipe-help">
          Aggregation functions: sum, count, average, min, max. Sort direction: asc or desc. An empty recipe exports all transformed columns.
        </p>
        {recipeError && <div className="recipe-error" role="alert">{recipeError}</div>}
      </div>

      {result && <LoadValidation summary={result.summary} />}
    </section>
  );
}

function LoadValidation({ summary }: { summary: LoadSummary }) {
  return (
    <div className="transform-validation">
      <div className="metrics load-metrics">
        <div><strong>{summary.source_rows.toLocaleString()}</strong><span>Source rows</span></div>
        <div><strong>{summary.output_rows.toLocaleString()}</strong><span>Output rows</span></div>
        <div><strong>{summary.grouped_columns.length}</strong><span>Grouped columns</span></div>
        <div><strong>{summary.aggregations_performed.length}</strong><span>Aggregations</span></div>
      </div>
      <div className="result-line">
        <strong>Created Load.xlsx{summary.kpi_summary_created ? " with KPI Summary" : ""}</strong>
        <span>{summary.output_file}</span>
      </div>
      <div className="load-detail-grid">
        <div>
          <h3>Grouped columns</h3>
          <div className="chips">{summary.grouped_columns.length ? summary.grouped_columns.map((column) => <span key={column}>{column}</span>) : <span>None</span>}</div>
        </div>
        <div>
          <h3>Aggregations performed</h3>
          <div className="chips columns">
            {summary.aggregations_performed.length ? summary.aggregations_performed.map((item) => <span key={item.alias}>{item.alias}: {item.function}({item.column})</span>) : <span>None</span>}
          </div>
        </div>
      </div>
    </div>
  );
}

type TransformCardProps = {
  recipeText: string;
  recipeError: string | null;
  result: TransformResult | null;
  transforming: boolean;
  onRecipeChange: (value: string) => void;
  onRun: () => void;
};

function TransformCard({ recipeText, recipeError, result, transforming, onRecipeChange, onRun }: TransformCardProps) {
  return (
    <section className="profile-card transform-card">
      <div className="transform-heading">
        <div>
          <p className="eyebrow">Pipeline stage 2</p>
          <h2>Transform</h2>
          <p className="muted">Edit rule JSON, validate it locally, and create Transform.xlsx from Extract.xlsx.</p>
        </div>
        <button className="primary-button" type="button" onClick={onRun} disabled={transforming}>
          {transforming ? "Running Transform..." : result ? "Run Transform again" : "Run Transform"}
        </button>
      </div>

      <div className="recipe-editor">
        <div className="editor-title">
          <label htmlFor="transform-recipe">Recipe Editor</label>
          <span>transform_recipe.json</span>
        </div>
        <textarea
          id="transform-recipe"
          value={recipeText}
          onChange={(event) => onRecipeChange(event.target.value)}
          spellCheck={false}
          disabled={transforming}
        />
        <p className="recipe-help">
          Calculated expressions reference columns as <code>{`{Amount} * {Quantity}`}</code>. Filter operators: eq, neq, gt, gte, lt, lte, contains, not_contains, is_blank, not_blank, in.
        </p>
        {recipeError && <div className="recipe-error" role="alert">{recipeError}</div>}
      </div>

      {result && <TransformValidation summary={result.summary} />}
    </section>
  );
}

function TransformValidation({ summary }: { summary: TransformSummary }) {
  return (
    <div className="transform-validation">
      <div className="comparison-grid">
        <ValidationBlock title="Before" metrics={summary.before} />
        <ValidationBlock title="After" metrics={summary.after} />
      </div>
      <div className="change-counts">
        <span><strong>{summary.filtered_rows}</strong> filtered rows</span>
        <span><strong>{summary.duplicates_removed}</strong> duplicates removed</span>
      </div>
      <div className="result-line"><strong>Created Transform.xlsx</strong><span>{summary.output_file}</span></div>
      <h3>Output columns</h3>
      <div className="chips columns">{summary.after.columns.map((column, index) => <span key={`${column}-${index}`}>{column}</span>)}</div>
    </div>
  );
}

function ValidationBlock({ title, metrics }: { title: string; metrics: ValidationMetrics }) {
  return (
    <div className="validation-block">
      <h3>{title}</h3>
      <div><span>Rows</span><strong>{metrics.row_count.toLocaleString()}</strong></div>
      <div><span>Columns</span><strong>{metrics.column_count.toLocaleString()}</strong></div>
      <div><span>Blank values</span><strong>{metrics.blank_values.toLocaleString()}</strong></div>
    </div>
  );
}

type ExtractCardProps = {
  profile: FileProfile;
  summary: ExtractSummary | null;
  selectedSheet: string;
  extracting: boolean;
  onSheetChange: (sheet: string) => void;
  onRun: () => void;
};

function ExtractCard({ profile, summary, selectedSheet, extracting, onSheetChange, onRun }: ExtractCardProps) {
  return (
    <section className="profile-card extract-card">
      <div className="extract-controls">
        <div>
          <p className="eyebrow">Pipeline stage 1</p>
          <h2>Extract</h2>
          <p className="muted">Copy usable source data into a clean workbook without changing the raw file.</p>
        </div>
        <div className="extract-actions">
          <label htmlFor="extract-sheet">Source sheet</label>
          <select id="extract-sheet" value={selectedSheet} onChange={(event) => onSheetChange(event.target.value)} disabled={extracting}>
            {profile.sheet_names.map((sheet) => <option key={sheet} value={sheet}>{sheet}</option>)}
          </select>
          <button className="primary-button" type="button" onClick={onRun} disabled={!selectedSheet || extracting}>
            {extracting ? "Running Extract..." : summary ? "Run Extract again" : "Run Extract"}
          </button>
        </div>
      </div>

      {summary && <div className="extract-summary">
        <div className="metrics extract-metrics">
          <div><strong>{summary.input_rows.toLocaleString()}</strong><span>Input rows</span></div>
          <div><strong>{summary.output_rows.toLocaleString()}</strong><span>Output rows</span></div>
          <div><strong>{summary.removed_empty_rows.toLocaleString()}</strong><span>Removed empty rows</span></div>
        </div>
        <div className="result-line"><strong>Created Extract.xlsx</strong><span>{summary.output_file}</span></div>
        <h3>Output columns</h3>
        <div className="chips columns">{summary.columns.map((column, index) => <span key={`${column}-${index}`}>{column}</span>)}</div>
      </div>}
    </section>
  );
}

function ProfileCard({ profile }: { profile: FileProfile }) {
  return (
    <section className="profile-card">
      <div className="profile-heading">
        <div><p className="eyebrow">Imported file</p><h2>{profile.file_name}</h2></div>
        <span className="file-type">{profile.file_type}</span>
      </div>
      <div className="metrics">
        <div><strong>{profile.row_count.toLocaleString()}</strong><span>Data rows</span></div>
        <div><strong>{profile.column_count.toLocaleString()}</strong><span>Max columns</span></div>
        <div><strong>{profile.sheet_names.length}</strong><span>Sheets</span></div>
      </div>
      <div className="profile-details">
        <div><h3>Sheets</h3><div className="chips">{profile.sheet_names.map((name) => <span key={name}>{name}</span>)}</div></div>
        <div><h3>Detected columns</h3><div className="chips columns">{profile.columns.map((name, index) => <span key={`${name}-${index}`}>{name}</span>)}</div></div>
      </div>
    </section>
  );
}

export default App;
