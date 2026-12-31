import { useCallback, useEffect, useState } from 'react'
import { ScanFace, Trash2 } from 'lucide-react'
import PageHeader from '../components/PageHeader'
import './Users.css'
import './People.css'

const when = iso => new Date(iso).toLocaleTimeString()

// Industrial sites: unnamed people followed across cameras, with their short clips
function TrackedPeople({ onOpenAlerts }) {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    try {
      const response = await fetch('/api/tags')
      if (!response.ok) throw new Error('Unable to load the people seen')
      setData(await response.json())
      setError('')
    } catch (err) {
      setError(err.message)
    }
  }, [])

  useEffect(() => {
    const first = setTimeout(load, 0)
    const timer = setInterval(load, 5000)
    return () => {
      clearTimeout(first)
      clearInterval(timer)
    }
  }, [load])

  async function remove(url, question) {
    if (!window.confirm(question)) return
    await fetch(url, { method: 'DELETE' }).catch(() => {})
    load()
  }

  return (
    <div className="ov-page">
      <PageHeader
        icon={ScanFace}
        title="People"
        subtitle="Each person keeps one number on every camera. No names."
        crumbs={['VIGIL', 'People']}
        onOpenAlerts={onOpenAlerts}
        onRefresh={load}
      />

      {error && <p className="pp-error">{error}</p>}

      {data && (
        <p className="pp-note">
          A person is forgotten {data.keep_hours} hours after they were last seen. Tell the people
          on site that they are being followed across cameras.
        </p>
      )}
      {data && !data.enabled && (
        <p className="pp-note">Following people is switched off (Settings, Detection).</p>
      )}
      {data && !data.models_ready && <p className="pp-note">The models are loading.</p>}
      {data && data.people.length === 0 && (
        <p className="pp-note">No one yet. Turn analysis on for a camera.</p>
      )}

      {data && data.total > 0 && (
        <p>
          <button
            type="button"
            className="pp-delete"
            onClick={() => remove('/api/tags', 'Delete everyone and all their clips?')}
          >
            <Trash2 size={16} /> Delete all ({data.total})
          </button>
        </p>
      )}

      {data?.people.map(person => (
        <section className="pp-card" key={person.person}>
          <div className="pp-person">
            <div>
              <h2>Person #{person.person}</h2>
              <p className="pp-note">Last seen {when(person.last_seen)}</p>
            </div>
            <button
              type="button"
              className="pp-delete"
              onClick={() => remove(`/api/tags/${person.person}`, `Delete Person #${person.person} and their clips?`)}
            >
              <Trash2 size={16} /> Delete
            </button>
          </div>
          <div className="pp-clips">
            {person.sightings.map(sighting => (
              <figure key={sighting.id}>
                {sighting.clip
                  ? <video src={`/api/tags/clips/${sighting.id}.mp4`} autoPlay loop muted playsInline />
                  : <div className="pp-noclip">No clear view</div>}
                <figcaption>
                  {sighting.camera}
                  <small>{when(sighting.from)} to {when(sighting.to)}</small>
                </figcaption>
              </figure>
            ))}
          </div>
        </section>
      ))}
    </div>
  )
}

export default TrackedPeople
