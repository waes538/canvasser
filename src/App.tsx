import {useEffect, useState} from 'react';
import {SAMPLE_LAB, buildCoachingPlan, type CoachingPlan} from './coach';

type RecordedRun = {
  timestamp_utc?: string;
  status?: string;
  error?: string;
  lab_name?: string | null;
  dry_run?: boolean;
};

const ARCHITECTURE = [
  {
    name: 'Web shell',
    path: 'src/',
    detail: 'Vite, React 19, and Tailwind 4. npm run dev serves this coach on port 3000.',
  },
  {
    name: 'Lab runner',
    path: 'vocareum-aws-agent/main.py',
    detail: 'CLI that opens a lab, plans tasks, and records the outcome in results.json.',
  },
  {
    name: 'Browser session',
    path: 'vocareum-aws-agent/browser_manager.py',
    detail: 'Playwright context for Canvas and Vocareum. It can restore cookies from browser_session/.',
  },
  {
    name: 'Lab controls',
    path: 'vocareum-aws-agent/vocareum_controller.py',
    detail: 'Reads instructions, parses temporary AWS credentials, and reads the grade text.',
  },
  {
    name: 'Planner',
    path: 'vocareum-aws-agent/lab_solver.py',
    detail: 'Turns Markdown into an execution plan. Live planning needs an LLM key. This page plans offline.',
  },
  {
    name: 'Narration',
    path: 'vocareum-aws-agent/narrator.py',
    detail: 'Background speech for each step. Unit tests inject a fake speaker so audio is optional.',
  },
];

const ASSETS = [
  {
    label: 'Launch screenshots',
    path: 'public/assets/aistudio/',
    note: 'Canvas and Vocareum failure captures from 28 Nov 2026.',
  },
  {
    label: 'Recorded UI runs',
    path: 'public/assets/aistudio/results_0acc57b9.json',
    note: 'Four dry runs. Two missed the Canvas launch control. Two missed Start Lab.',
  },
  {
    label: 'Latest agent run',
    path: 'results.json',
    note: 'Monitoring Infrastructure failed with Gemini 401, API key not valid.',
  },
  {
    label: 'Monitoring failure shot',
    path: 'screenshots/20261128_092617_failure_186-_JAWS_-Lab_-_Monitoring_Infrastructure.png',
    note: 'Screenshot taken when that run failed.',
  },
  {
    label: 'Committed browser profile',
    path: 'browser_session/',
    note: 'Tracked Chrome profile, including Cookies and Login Data. Treat it as a secret.',
  },
];

const SHOTS = [
  '20261128_012555_canvas_lti_launch_missing_45033496.png',
  '20261128_012801_canvas_lti_launch_missing_92538f31.png',
  '20261128_012802_failure_04909d2e.png',
  '20261128_014049_failure_c1fa06f8.png',
  '20261128_014445_failure_6b939cc0.png',
  'Screenshot_2026-11-28_at_01.00.38_0912b809.png',
];

export default function App() {
  const [instructions, setInstructions] = useState('');
  const [plan, setPlan] = useState<CoachingPlan | null>(null);
  const [planError, setPlanError] = useState('');
  const [runs, setRuns] = useState<RecordedRun[]>([]);
  const [runsError, setRunsError] = useState('');
  const [activeShot, setActiveShot] = useState(SHOTS[0]);

  useEffect(() => {
    let cancelled = false;
    fetch('/assets/aistudio/results_0acc57b9.json')
      .then((response) => {
        if (!response.ok) {
          throw new Error(`Asset request failed (${response.status}).`);
        }
        return response.json();
      })
      .then((data: RecordedRun[]) => {
        if (!cancelled) {
          setRuns(data);
        }
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setRunsError(error instanceof Error ? error.message : 'Could not load recorded runs.');
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  function planFrom(text: string) {
    try {
      setPlan(buildCoachingPlan(text));
      setPlanError('');
    } catch (error) {
      setPlan(null);
      setPlanError(error instanceof Error ? error.message : 'Could not build a plan.');
    }
  }

  return (
    <div className="page">
      <header className="hero">
        <p className="eyebrow">Canvasser</p>
        <h1>AWS Lab Coach</h1>
        <p className="lede">
          Read a lab guide, turn it into an ordered checklist, and review the failures already recorded in this
          repository. Planning on this page stays in the browser.
        </p>
      </header>

      <main>
        <section className="panel" aria-labelledby="architecture-heading">
          <h2 id="architecture-heading">Repository architecture</h2>
          <div className="cards">
            {ARCHITECTURE.map((item) => (
              <article key={item.path} className="card">
                <h3>{item.name}</h3>
                <code>{item.path}</code>
                <p>{item.detail}</p>
              </article>
            ))}
          </div>
        </section>

        <section className="panel" aria-labelledby="assets-heading">
          <h2 id="assets-heading">Assets and recorded errors</h2>
          <ul className="asset-list">
            {ASSETS.map((asset) => (
              <li key={asset.path}>
                <strong>{asset.label}</strong>
                <code>{asset.path}</code>
                <span>{asset.note}</span>
              </li>
            ))}
          </ul>

          <h3>Runs loaded from the repo</h3>
          {runsError ? <p className="error">{runsError}</p> : null}
          <ul className="runs" data-testid="recorded-runs">
            {runs.map((run) => (
              <li key={run.timestamp_utc}>
                <span className="status">{run.status}</span>
                <span>{run.error}</span>
              </li>
            ))}
          </ul>
          <p className="note">
            Latest root result: Monitoring Infrastructure failed with <code>401 UNAUTHENTICATED</code> because the
            Gemini API key was not valid.
          </p>

          <div className="shot-layout">
            <img
              src={`/assets/aistudio/${activeShot}`}
              alt="Failure screenshot from the lab agent"
            />
            <div className="shot-list">
              {SHOTS.map((shot) => (
                <button
                  key={shot}
                  type="button"
                  className={shot === activeShot ? 'shot active' : 'shot'}
                  onClick={() => setActiveShot(shot)}
                >
                  {shot.replaceAll('_', ' ')}
                </button>
              ))}
            </div>
          </div>
        </section>

        <section className="panel" aria-labelledby="coach-heading">
          <h2 id="coach-heading">Coach a lab</h2>
          <label htmlFor="instructions">Lab instructions</label>
          <textarea
            id="instructions"
            value={instructions}
            onChange={(event) => setInstructions(event.target.value)}
            placeholder="Paste Markdown from the lab guide."
            rows={12}
          />
          <div className="actions">
            <button
              type="button"
              className="primary"
              onClick={() => planFrom(instructions)}
            >
              Build coaching plan
            </button>
            <button
              type="button"
              onClick={() => {
                setInstructions(SAMPLE_LAB);
                planFrom(SAMPLE_LAB);
              }}
            >
              Load sample lab
            </button>
            <button
              type="button"
              onClick={() => {
                setInstructions('');
                setPlan(null);
                setPlanError('');
              }}
            >
              Clear
            </button>
          </div>
          {planError ? (
            <p className="error" role="alert" data-testid="plan-error">
              {planError}
            </p>
          ) : null}
          {plan ? (
            <div data-testid="plan-output">
              <h3>{plan.title}</h3>
              <ol className="plan">
                {plan.tasks.map((task) => (
                  <li key={task.id}>
                    <h4>{task.title}</h4>
                    <p>{task.detail}</p>
                    {task.commands.map((command) => (
                      <pre key={command}>
                        <code>{command}</code>
                      </pre>
                    ))}
                    <p className="caution">{task.caution}</p>
                  </li>
                ))}
              </ol>
            </div>
          ) : null}
        </section>
      </main>
    </div>
  );
}
