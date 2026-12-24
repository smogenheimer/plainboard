"""The builder: PlainBoard's container on a build server. It connects out like an external runner
(connect.py) and runs one container per build (engine.py). The same image as the runner's, started with
``plainboard_runner.builder.main``; it holds no sign-ins, no repository access and no agents.

    main.py      the routes, the connection
    engine.py    a build from start to end, and again after a restart
    docker.py    Docker's API, over its socket
    images.py    the prepared image of a project
    store.py     received code: one bare object store per project and repository
    checkout.py  the code into a build's folder; runs in a container, not here
    space.py     disk: what it causes, limits, cleaning
    output.py    a build's output, with a limit

Below ``config.ROOT``, the same path on the machine and in this container (Docker mounts by the machine's):

    projects/<project>/<repository>/<slot>          the folder a build runs in, kept between builds
    projects/<project>/<repository>/.state/<slot>   git's index for it, out of the builds' reach
    projects/<project>/<repository>/.objects        the received code
    projects/<project>/cache                        download caches, shared inside the project
    builds/<id>/                                    a build's record, output and exit code
    trash/                                          on its way out"""
