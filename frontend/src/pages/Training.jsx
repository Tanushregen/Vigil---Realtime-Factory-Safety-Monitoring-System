import { useCallback, useEffect, useRef, useState } from 'react'
import { GraduationCap, Trash2, X } from 'lucide-react'
import PageHeader from '../components/PageHeader'
import './Metrics.css'
import './Training.css'

const clamp = value => Math.min(1, Math.max(0, value))
const readable = name => name.replace(/_/g, ' ')

async function api(path, options) {
  const response = await fetch(`/api/learning${path}`, options)
  if (!response.ok) throw new Error('The training data could not be reached')
  return response.json()
}

// One frame: drag to draw a box around every object the list names
function Labeller({ sample, onDone }) {
  // blind frames start empty: they check the labellers, so must not be led by them
  const start = () => (sample.labels ?? (sample.blind ? [] : sample.auto?.labels ?? sample.proposed) ?? [])
    .map(({ object, box }) => ({ object, box }))
  const [boxes, setBoxes] = useState(start)
  const [object, setObject] = useState(sample.objects[0] || '')
  const [drag, setDrag] = useState(null)
  const [error, setError] = useState('')
  const stage = useRef(null)

  const point = event => {
    const area = stage.current.getBoundingClientRect()
    return [clamp((event.clientX - area.left) / area.width), clamp((event.clientY - area.top) / area.height)]
  }
  const asBox = ([ax, ay], [bx, by]) => [Math.min(ax, bx), Math.min(ay, by), Math.max(ax, bx), Math.max(ay, by)]

  function finish(event) {
    if (!drag) return
    const box = asBox(drag.from, point(event))
    setDrag(null)
    // a click without a drag is not a box
    if (object && box[2] - box[0] > 0.01 && box[3] - box[1] > 0.01) setBoxes([...boxes, { object, box }])
  }

  async function send(method, suffix, body) {
    try {
      await api(`/samples/${sample.id}${suffix}`, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: body && JSON.stringify(body),
      })
      onDone()
    } catch (err) {
      setError(err.message)
    }
  }

  const shown = drag ? [...boxes, { object, box: asBox(drag.from, drag.to) }] : boxes

  return (
    <article className="ov-card tr-sample">
      <p className="ov-card-note">
        {sample.camera_name || `Camera ${sample.camera_id}`} · {new Date(sample.created * 1000).toLocaleString()}
        {sample.review === 'false' && ' · marked as a false alert'}
        {sample.blind && sample.labels == null && ' · blind check: draw everything you see'}
        {!sample.blind && sample.labels == null && sample.auto && ' · suggested by Claude, please check'}
      </p>
      <div
        ref={stage}
        className="tr-stage"
        onPointerDown={event => {
          event.currentTarget.setPointerCapture(event.pointerId)
          setDrag({ from: point(event), to: point(event) })
        }}
        onPointerMove={event => drag && setDrag({ ...drag, to: point(event) })}
        onPointerUp={finish}
      >
        <img src={`/api/learning/samples/${sample.id}/image`} alt="Camera frame to label" draggable="false" />
        {shown.map(({ object: name, box }, index) => (
          <span
            key={index}
            className="tr-box"
            style={{
              left: `${box[0] * 100}%`, top: `${box[1] * 100}%`,
              width: `${(box[2] - box[0]) * 100}%`, height: `${(box[3] - box[1]) * 100}%`,
            }}
          >
            <b>{readable(name)}</b>
          </span>
        ))}
      </div>

      <div className="tr-tools">
        <label>
          Draw
          <select value={object} onChange={event => setObject(event.target.value)}>
            {sample.objects.map(name => <option key={name} value={name}>{readable(name)}</option>)}
          </select>
        </label>
        {boxes.map(({ object: name }, index) => (
          <button key={index} type="button" className="tr-chip" onClick={() => setBoxes(boxes.filter((_, i) => i !== index))}>
            {readable(name)} <X size={13} />
          </button>
        ))}
      </div>

      <div className="tr-tools">
        <button type="button" className="tr-save" onClick={() => send('PUT', '/labels', { labels: boxes, objects: sample.objects })}>
          {boxes.length ? `Save ${boxes.length} box${boxes.length > 1 ? 'es' : ''}` : 'Save: none of these are here'}
        </button>
        <button type="button" className="tr-chip" onClick={() => send('DELETE', '')}>
          <Trash2 size={13} /> Delete frame
        </button>
      </div>
      {error && <p className="tr-error">{error}</p>}
    </article>
  )
}

function Training({ onOpenAlerts }) {
  const [status, setStatus] = useState(null)
  const [queue, setQueue] = useState(null)
  const [state, setState] = useState('unlabelled')
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    try {
      const [nextStatus, nextQueue] = await Promise.all([api('/status'), api(`/samples?state=${state}`)])
      setStatus(nextStatus)
      setQueue(nextQueue)
      setError('')
    } catch (err) {
      setError(err.message)
    }
  }, [state])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    load()
  }, [load])

  const sample = queue?.items[0]
  const labelling = status?.labelling

  async function act(path) {
    try {
      const response = await fetch(`/api/learning${path}`, { method: 'POST' })
      const body = await response.json().catch(() => ({}))
      await load()
      if (!response.ok) setError(body.detail || 'That did not work')
    } catch {
      setError('The server could not be reached')
    }
  }

  useEffect(() => {
    if (!labelling?.running) return undefined
    const timer = setTimeout(load, 3000)
    return () => clearTimeout(timer)
  }, [labelling, load])

  return (
    <section className="tr-page">
      <PageHeader
        icon={GraduationCap}
        title="Training"
        subtitle="Correct the boxes; the detectors learn from them"
        crumbs={['Training']}
        onOpenAlerts={onOpenAlerts}
        onRefresh={load}
      />
      {error && <p className="tr-error">{error}</p>}

      <div className="tr-tools">
        {['unlabelled', 'claude', 'labelled'].map(value => (
          <button key={value} type="button" className={`tr-chip ${state === value ? 'on' : ''}`} onClick={() => setState(value)}>
            {{ unlabelled: 'To label', claude: 'Done by Claude', labelled: 'Labelled' }[value]}
          </button>
        ))}
        {queue && <span className="ov-card-note">{queue.total} frames</span>}
      </div>

      {labelling && (
        <div className="tr-tools">
          <button type="button" className="tr-save" disabled={labelling.running || !labelling.waiting} onClick={() => act('/autolabel')}>
            {labelling.running ? `Claude is labelling ${labelling.done} of ${labelling.total}` : labelling.waiting ? `Label ${labelling.waiting} waiting frames now` : 'Nothing waiting for Claude'}
          </button>
          <span className="ov-card-note">
            Claude labels new frames by itself: {labelling.today} of {labelling.limit} used today. Cut-outs of people and items are sent to it. Your part is the To label list.
          </span>
          {labelling.error && <span className="tr-error">{labelling.error}</span>}
        </div>
      )}

      {sample ? (
        <Labeller key={sample.id} sample={sample} onDone={load} />
      ) : queue && (
        <p className="ov-card-note">
          Nothing here. Frames are kept when a rule that names an object raises an alert, and once an hour otherwise.
        </p>
      )}

      {status?.objects.length > 0 && (
        <article className="ov-card">
          <p className="ov-card-label">Detectors</p>
          <table className="tr-table">
            <thead><tr><th>Object</th><th>To train on</th><th>To test on</th><th>Claude agreed</th><th>In use</th><th>New model</th></tr></thead>
            <tbody>
              {status.objects.map(row => (
                <tr key={row.object}>
                  <td>{readable(row.object)}</td>
                  <td>{row.train} of {row.need_train}</td>
                  <td>{row.test} of {row.need_test}</td>
                  <td>
                    {row.checks ? `${row.agreed} of ${row.checks} checks` : 'not checked'}
                    {row.trusted ? ' (used for training)' : ''}
                  </td>
                  <td>{row.model ? `Trained here (AP50 ${row.score?.toFixed(2) ?? '-'})` : 'General detector'}</td>
                  <td>
                    {row.candidate ? (
                      <>
                        AP50 {row.candidate.beat.toFixed(2)} → {row.candidate.score.toFixed(2)}. Tried live on{' '}
                        {row.candidate.frames} of {status.need_shadow}: {row.candidate.more} frames with more boxes,{' '}
                        {row.candidate.fewer} with fewer.{' '}
                        <button type="button" className="tr-chip" disabled={row.candidate.frames < status.need_shadow} onClick={() => act(`/candidates/${row.object}/approve`)}>
                          Use it
                        </button>{' '}
                        <button type="button" className="tr-chip" onClick={() => act(`/candidates/${row.object}/reject`)}>Discard</button>
                      </>
                    ) : '-'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="ov-card-note">
            Claude's labels train an item once {status.need_checks} blind checks agree. Once a row has enough frames, run on the server: python -m app.learning.train --all
          </p>
        </article>
      )}

      {status?.thresholds.length > 0 && (
        <article className="ov-card">
          <p className="ov-card-label">Alert thresholds, tuned from reviews</p>
          <table className="tr-table">
            <thead><tr><th>Camera</th><th>Rule</th><th>Reviews (false)</th><th>Missed</th><th>Score needed</th></tr></thead>
            <tbody>
              {status.thresholds.map(row => (
                <tr key={`${row.camera}-${row.rule}-${row.decided_by}`}>
                  <td>{row.camera}</td>
                  <td>{row.rule}</td>
                  <td>{row.reviews} ({row.false})</td>
                  <td>{row.missed}</td>
                  <td>
                    {row.threshold}%
                    {row.reviews + row.missed < row.needed ? ` (default until ${row.needed} verdicts)` : ` (default ${row.default}%)`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </article>
      )}
    </section>
  )
}

export default Training
