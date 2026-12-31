import { useEffect, useState } from 'react'
import './DeskActivity.css'

const time = seconds => {
  const minutes = Math.floor(seconds / 60)
  return minutes >= 60
    ? `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, '0')}m`
    : `${minutes}m ${String(seconds % 60).padStart(2, '0')}s`
}

// Live view of office areas: who is at a desk or on a phone, and today's totals
function DeskActivity({ cameraId }) {
  const [data, setData] = useState(null)
  const [tick, setTick] = useState(0)

  useEffect(() => {
    let stopped = false
    let timer

    async function load() {
      try {
        const response = await fetch(`/api/cameras/${cameraId}/activity`)
        if (response.ok && !stopped) {
          setData(await response.json())
          setTick(Date.now())
        }
      } catch {
        // the next round tries again
      }
      if (!stopped) timer = setTimeout(load, 1500)
    }

    load()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [cameraId])

  if (!data) return null

  return (
    <section className="detail-card da-card">
      <h2>Desk activity</h2>
      <p>
        Office areas only. Only people enrolled on the People page are named; everyone else
        is Unknown. Saved totals are per area. Tell the people in view that this is being measured.
      </p>

      {data.reason && <p className="da-note">{data.reason}</p>}

      {data.live && (
        <>
          <img
            className="da-view"
            src={`/api/cameras/${cameraId}/activity/frame.jpg?t=${tick}`}
            alt="Live desk activity"
          />
          {!data.phones_ready && <p className="da-note">Phone detection is still loading.</p>}
        </>
      )}

      {data.people.length > 0 && (
        <table className="da-table">
          <thead>
            <tr><th>Person</th><th>Area</th><th>Now</th><th>At desk</th><th>On phone</th></tr>
          </thead>
          <tbody>
            {data.people.map(person => (
              <tr key={person.id}>
                <td>
                  {person.name}
                  {person.by && <small className="da-by"> by {person.by}</small>}
                </td>
                <td>{person.area}</td>
                <td><span className={person.status === 'On phone' ? 'da-phone' : 'da-desk'}>{person.status}</span></td>
                <td>{time(person.desk_seconds)}</td>
                <td>{time(person.phone_seconds)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {data.areas.length > 0 && (
        <table className="da-table">
          <thead>
            <tr><th>Today, by area</th><th>At desk</th><th>On phone</th><th>Away (empty)</th></tr>
          </thead>
          <tbody>
            {data.areas.map(area => (
              <tr key={area.id}>
                <td>{area.name}</td>
                <td>{time(area.desk_seconds)}</td>
                <td>{time(area.phone_seconds)}</td>
                <td>{time(area.away_seconds)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}

export default DeskActivity
