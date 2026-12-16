import { useEffect, useState } from "react";

type Project = { name: string };

export default function App() {
  const [projects, setProjects] = useState<Project[] | null>(null);

  useEffect(() => {
    fetch("/api/projects")
      .then((response) => response.json())
      .then(setProjects);
  }, []);

  return (
    <main>
      <h1>Omnimaestro</h1>
      {projects === null ? (
        <p>Loading projects...</p>
      ) : (
        <ul>
          {projects.map((project) => (
            <li key={project.name}>{project.name}</li>
          ))}
        </ul>
      )}
    </main>
  );
}
