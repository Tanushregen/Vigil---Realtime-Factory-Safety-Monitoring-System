import { useCallback, useEffect, useState } from 'react'
import { ScanFace, Trash2 } from 'lucide-react'
import PageHeader from '../components/PageHeader'
import { errorMessage } from '../auth/authContext'
import './Users.css'
import './People.css'

async function request(url, options = {}) {
  const response = await fetch(url, options)
  const data = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(errorMessage(data, 'Request failed'))
  return data
}

// Staff enrolled for face recognition on the office Desk activity view
function People({ onOpenAlerts }) {
  const [data, setData] = useState(null)
  const [name, setName] = useState('')
  const [consent, setConsent] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    try {
      setData(await request('/api/people'))
    } catch (err) {
      setError(err.message)
    }
  }, [])

  const loading = data !== null && !data.models_ready

  useEffect(() => {
    let cancelled = false
    request('/api/people')
      .then(result => { if (!cancelled) setData(result) })
      .catch(err => { if (!cancelled) setError(err.message) })
    return () => { cancelled = true }
  }, [])

  // the models download on first use: ask again until they are there
  useEffect(() => {
    if (!loading) return undefined
    const timer = setInterval(load, 5000)
    return () => clearInterval(timer)
  }, [loading, load])

  async function run(action) {
    setBusy(true)
    setError('')
    try {
      await action()
    } catch (err) {
      setError(err.message)
    }
    await load()
    setBusy(false)
  }

  function addPerson(event) {
    event.preventDefault()
    run(async () => {
      await request('/api/people', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, consent }),
      })
      setName('')
      setConsent(false)
    })
  }

  function addPhotos(person, input) {
    const files = [...input.files]
    input.value = ''
    run(async () => {
      for (const file of files) {
        await request(`/api/people/${person.id}/photos`, {
          method: 'POST',
          headers: { 'Content-Type': file.type || 'application/octet-stream' },
          body: file,
        }).catch(err => { throw new Error(`${file.name}: ${err.message}`) })
      }
    })
  }

  function remove(person) {
    if (!window.confirm(`Delete ${person.name} and their face data?`)) return
    run(() => request(`/api/people/${person.id}`, { method: 'DELETE' }))
  }

  return (
    <div className="ov-page">
      <PageHeader
        icon={ScanFace}
        title="People"
        subtitle="Staff who can be named on the Desk activity view"
        crumbs={['VIGIL', 'People']}
        onOpenAlerts={onOpenAlerts}
        onRefresh={load}
      />

      {loading && <p className="pp-note">The face models are loading. Photos can be added when they are ready.</p>}
      {error && <p className="pp-error">{error}</p>}

      <section className="pp-card">
        <h2>Add a person</h2>
        <form className="pp-form" onSubmit={addPerson}>
          <input
            value={name}
            onChange={event => setName(event.target.value)}
            placeholder="Full name"
            maxLength={60}
            required
          />
          <label>
            <input type="checkbox" checked={consent} onChange={event => setConsent(event.target.checked)} />
            This person has given written consent to face recognition
          </label>
          <button type="submit" disabled={busy || !consent || !name.trim()}>Add</button>
        </form>
        <p className="pp-note">
          Add 3 to 5 clear photos of each person: one face per photo, looking roughly at the camera.
          Only the face numbers and a small face picture are stored, both encrypted.
        </p>
      </section>

      {data && data.people.length === 0 && <p className="pp-note">No one is enrolled yet.</p>}

      {data?.people.map(person => (
        <section className="pp-card pp-person" key={person.id}>
          <div>
            <h2>{person.name}</h2>
            <p className="pp-note">
              Consent recorded by {person.consent_by} on {new Date(person.consent_at).toLocaleDateString()}
            </p>
            <div className="pp-photos">
              {person.photos.map(id => (
                <img key={id} src={`/api/people/photos/${id}.jpg`} alt={person.name} />
              ))}
              {person.photos.length === 0 && <span className="pp-note">No photos yet, so not recognised.</span>}
            </div>
          </div>
          <div className="pp-actions">
            <label className="pp-upload">
              Add photos
              <input
                type="file"
                accept="image/jpeg,image/png"
                multiple
                disabled={busy || loading}
                onChange={event => addPhotos(person, event.target)}
              />
            </label>
            <button type="button" className="pp-delete" disabled={busy} onClick={() => remove(person)}>
              <Trash2 size={16} /> Delete
            </button>
          </div>
        </section>
      ))}
    </div>
  )
}

export default People
