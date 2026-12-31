import { useEffect, useState } from 'react'
import './DeskActivity.css'

// Industrial sites: the camera's picture with each person's number
function LivePeople({ cameraId }) {
  const [data, setData] = useState(null)
  const [tick, setTick] = useState(0)

  useEffect(() => {
    let stopped = false
    let timer

    async function load() {
      try {
        const response = await fetch(`/api/cameras/${cameraId}/people`)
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
      <h2>People</h2>
      <p>Each person keeps the same number on every camera. No names.</p>
      {data.reason && <p className="da-note">{data.reason}</p>}
      {data.live && (
        <img
          className="da-view"
          src={`/api/cameras/${cameraId}/people/frame.jpg?t=${tick}`}
          alt="People with their numbers"
        />
      )}
    </section>
  )
}

export default LivePeople
