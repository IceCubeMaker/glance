"""Role and Project classes for the 3-layer agent system.

- Role: carries permissions, tasks, and a max agent limit
- Project: contains roles that agents can be assigned to
- Agents can have multiple roles and rotate through them
"""

from __future__ import annotations


class Role:
    """A role that agents can carry. Contains permissions, tasks, and a max agent limit.

    Attributes:
        name: The role name/identifier
        permissions: Set of permission strings (e.g. "read", "write", "execute", "claim")
        tasks: List of task descriptions/assignments for this role
        max_agents: Maximum number of agents that can carry this role simultaneously
        required_skills: Optional set of skills required for this role
        preferred_models: Optional list of model names preferred for this role
    """

    def __init__(
        self,
        name,
        permissions=None,
        tasks=None,
        max_agents=1,
        required_skills=None,
        preferred_models=None,
    ):
        self.name = name
        self.permissions = permissions or set()
        self.tasks = tasks or []
        self.max_agents = max_agents
        self.required_skills = required_skills or set()
        self.preferred_models = preferred_models or []

    def __repr__(self):
        return f"Role({self.name!r})"


class Project:
    """A project that contains roles. Agents can be assigned roles from a project.

    Attributes:
        name: The project name/identifier
        roles: List of Role objects belonging to this project
        description: Optional project description
    """

    def __init__(self, name, roles=None, description=None):
        self.name = name
        self.roles = roles or []
        self.description = description

    def __repr__(self):
        return f"Project({self.name!r})"


# Helper: count how many agents currently have a given role assigned
def role_agent_count(runner, role_name):
    """Count agents currently assigned to a role by name."""
    count = 0
    # Iterate over all session runners stored in the runner's session meta or use the module-level dict
    # Here we use the runner's session to access other agents' runners if available
    # For now, check the session meta for assigned_roles
    # Note: This function counts based on session meta; for a full count, use the server's runner registry
    # We'll check common patterns: look at all known sessions
    from glance import agent as agent_module

    for sid, r in agent_module.runners.items():
        meta = r.session.meta
        if meta.get("assigned_roles"):
            if role_name in meta["assigned_roles"]:
                count += 1
    return count


# Helper: find a role by name in a project
def find_role_in_project(project, role_name):
    """Find a role by name in a project."""
    for role in project.roles:
        if role.name == role_name:
            return role
    return None


# Helper: check if an agent can be assigned to a role (max_agents not exceeded)
def can_assign_role(runner, role):
    """Check if a role can accept another agent (max_agents not reached)."""
    current = role_agent_count(runner, role.name)
    return current < role.max_agents


# Helper: assign a role to an agent
def assign_role_to_agent(runner, agent_id, role):
    """Assign a role to an agent, updating the agent's meta."""
    # Access the runner's session meta directly via the runner object
    # runner is the Runner instance; use runner.session.meta
    meta = runner.session.meta
    assigned = meta.get("assigned_roles") or []
    if role.name not in assigned:
        assigned.append(role.name)
        meta["assigned_roles"] = assigned
        runner.session.save_meta()
    return True


# Helper: remove a role from an agent
def remove_role_from_agent(runner, agent_id, role_name):
    """Remove a role from an agent."""
    # Access the runner's session meta directly via the runner object
    r = runner
    meta = r.session.meta
    assigned = meta.get("assigned_roles") or []
    if role_name in assigned:
        assigned.remove(role_name)
        meta["assigned_roles"] = assigned
        r.session.save_meta()
    return True


# Helper: get all roles assigned to an agent
def get_assigned_roles(runner, agent_id):
    """Get all roles assigned to an agent."""
    r = runner
    meta = r.session.meta
    return meta.get("assigned_roles") or []


# Helper: assign roles from a project to a runner's agent
def assign_project_roles(runner, project):
    """Assign roles from a project to the runner's agent.

    Assigns roles respecting max_agents limits. If a role is full, skips to the next.
    The agent's assigned_roles meta is updated accordingly.
    """
    agent_id = runner.main.id
    meta = runner.session.meta
    assigned_roles = meta.get("assigned_roles") or []

    # Assign roles respecting max_agents limits
    for role in project.roles:
        # Check if this role is already assigned to the agent
        if role.name in assigned_roles:
            # Already assigned; ensure max_agents limit is not exceeded
            if can_assign_role(runner, role):
                continue  # Already assigned and within limit
            else:
                # Role is full, remove from assigned and skip
                assigned_roles.remove(role.name)
                meta["assigned_roles"] = assigned_roles
                runner.session.save_meta()
                continue

        # Check if role can accept another agent
        if can_assign_role(runner, role):
            assign_role_to_agent(runner, agent_id, role)
            assigned_roles.append(role.name)
            meta["assigned_roles"] = assigned_roles
            runner.session.save_meta()
        # else: role is full, skip to next role


# Helper: remove all roles from an agent (e.g., when project changes)
def remove_all_roles(runner, agent_id=None):
    """Remove all roles from an agent.

    If agent_id is None, removes from the main agent.
    """
    if agent_id is None:
        agent_id = runner.main.id
    meta = runner.session.meta
    assigned = meta.get("assigned_roles") or []
    if assigned:
        meta["assigned_roles"] = []
        runner.session.save_meta()
    return True


# Helper: get the next role an agent should move to after finishing current tasks
def get_next_role(runner, agent_id, project=None):
    """Get the next role an agent should move to after finishing the current one.

    Args:
        runner: The Runner object
        agent_id: The agent's session ID
        project: Optional Project object; if not None, uses this project's roles

    Returns:
        The Role object the agent should move to, or None if no more roles available.
    """
    from glance.agent import Agent

    # Get the project to use
    if project is None:
        project_meta = runner.session.meta.get("project")
        if project_meta:
            # Reconstruct project from stored meta
            roles_data = project_meta.get("roles", [])
            project = Project(
                name=project_meta.get("name", "unnamed"),
                roles=[Role(**rd) for rd in roles_data],
            )
        else:
            # No project assigned; check if runner has project
            project = getattr(runner, "project", None)

    if project is None:
        return None

    assigned = get_assigned_roles(runner, agent_id)

    if not assigned:
        # No roles assigned yet; find the first role in the project that can accept an agent
        for role in project.roles:
            if can_assign_role(runner, role):
                return role
        return None

    # Find the current role index and move to the next available role
    # Determine which role is currently active (the one with the lowest index that has open tasks)
    current_role_name = None
    for role_name in assigned:
        role = find_role_in_project(project, role_name)
        if role:
            current_role_name = role_name
            break

    if current_role_name is None:
        # Current role not found in project; find first available
        for role in project.roles:
            if can_assign_role(runner, role):
                return role
        return None

    # Rotate to the next available role
    current_idx = assigned.index(current_role_name)

    # Try roles after the current one, cycling through all assigned roles
    for i in range(1, len(assigned) + 1):
        next_idx = (current_idx + i) % len(assigned)
        next_role_name = assigned[next_idx]
        next_role = find_role_in_project(project, next_role_name)
        if next_role and can_assign_role(runner, next_role):
            return next_role

    # If all assigned roles are full, find any role in the project that can accept an agent
    for role in project.roles:
        if can_assign_role(runner, role):
            return role

    return None
