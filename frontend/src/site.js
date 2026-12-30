import { useEffect, useState } from 'react'

// Wording and camera locations for each site type (backend: app/site.py)
export const SITES = {
  industrial: {
    brand: 'FACTORY MONITORING',
    place: 'factory',
    overviewTitle: 'Factory Overview',
    dvrExample: 'Main Factory DVR',
    ruleExample: 'e.g. Helmet required in work zone',
    zoneExample: 'e.g. Press area',
    locations: ['Shop floor', 'Press area', 'Gate', 'Storage', 'Fire exit', 'Office', 'Other'],
  },
  office: {
    brand: 'OFFICE MONITORING',
    place: 'office',
    overviewTitle: 'Office Overview',
    dvrExample: 'Main Office DVR',
    ruleExample: 'e.g. No one in the server room after 8pm',
    zoneExample: 'e.g. Server room',
    locations: ['Reception', 'Open office', 'Meeting room', 'Server room', 'Entrance', 'Corridor', 'Fire exit', 'Other'],
  },
}

let lastType = 'industrial'

// Asks again whenever refreshKey changes, so a change on Settings shows on the next page
export function useSite(refreshKey) {
  const [type, setType] = useState(lastType)

  useEffect(() => {
    fetch('/api/site')
      .then(response => (response.ok ? response.json() : null))
      .then(data => {
        if (data && SITES[data.type]) {
          lastType = data.type
          setType(data.type)
        }
      })
      .catch(() => {})
  }, [refreshKey])

  return SITES[type]
}
