import json
from contextlib import closing

from pydantic import BaseModel, Field, StringConstraints, model_validator
from typing_extensions import Annotated

Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class Option(BaseModel):
    value: Key
    label: Label


class Question(BaseModel):
    id: Key
    prompt: Label
    options: list[Option] = Field(min_length=2, max_length=12)
    when: dict[Key, Key] = Field(default_factory=dict)


class QuestionTree(BaseModel):
    questions: list[Question] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def validate_order_and_choices(self):
        earlier = {}
        for question in self.questions:
            values = {option.value for option in question.options}
            if question.id in earlier or len(values) != len(question.options):
                raise ValueError("Question IDs and option values must be unique within their scope.")
            for condition, value in question.when.items():
                if condition not in earlier or value not in earlier[condition]:
                    raise ValueError("Conditions must reference an option on an earlier question.")
            earlier[question.id] = values
        return self


DEFAULT_TREE = QuestionTree.model_validate({"questions": [
    {"id": "exam", "prompt": "Are you preparing for a competitive exam?", "options": [
        {"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"},
    ]},
    {"id": "exam_goal", "prompt": "What would help you prepare for your exam?", "when": {"exam": "yes"}, "options": [
        {"value": "plan", "label": "A study plan"}, {"value": "practice", "label": "More practice"},
    ]},
    {"id": "interest", "prompt": "What would you like to focus on first?", "options": [
        {"value": "habits", "label": "Building a routine"}, {"value": "project", "label": "Starting a project"},
    ]},
]})

SCHEMA = """
CREATE TABLE IF NOT EXISTS question_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    tree TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS question_sessions (
    student_id TEXT PRIMARY KEY REFERENCES enrollments(student_id),
    tree TEXT NOT NULL,
    answers TEXT NOT NULL DEFAULT '{}'
);
"""


class QuestionConflict(Exception):
    pass


class QuestionFlow:
    def __init__(self, onboarding):
        self.onboarding = onboarding

    def initialize(self):
        with closing(self.onboarding.connect()) as connection, connection:
            connection.executescript(SCHEMA)
            connection.execute(
                "INSERT OR IGNORE INTO question_config VALUES (1, ?)", (DEFAULT_TREE.model_dump_json(),)
            )

    def config(self, tree=None):
        with closing(self.onboarding.connect()) as connection, connection:
            if tree is not None:
                connection.execute("UPDATE question_config SET tree = ? WHERE id = 1", (tree.model_dump_json(),))
            return json.loads(connection.execute("SELECT tree FROM question_config WHERE id = 1").fetchone()["tree"])

    @staticmethod
    def next_question(tree, answers):
        for question in tree["questions"]:
            if question["id"] not in answers and all(
                answers.get(key) == value for key, value in question["when"].items()
            ):
                return question
        return None

    def progress(self, student_id, answer=None):
        with closing(self.onboarding.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            enrollment = connection.execute(
                "SELECT stage FROM enrollments WHERE student_id = ?", (student_id,)
            ).fetchone()
            if enrollment is None:
                return None
            if enrollment["stage"] not in ("awaiting_in_app_onboarding", "onboarded"):
                raise QuestionConflict("Record the student's first login before starting in-app onboarding.")
            connection.execute(
                "INSERT OR IGNORE INTO question_sessions (student_id, tree) "
                "SELECT ?, tree FROM question_config WHERE id = 1", (student_id,),
            )
            session = connection.execute(
                "SELECT tree, answers FROM question_sessions WHERE student_id = ?", (student_id,)
            ).fetchone()
            tree = json.loads(session["tree"])
            answers = json.loads(session["answers"])
            question = self.next_question(tree, answers)
            if answer is not None:
                question_id, value = answer
                if question_id in answers:
                    if answers[question_id] != value:
                        raise QuestionConflict("That question already has a different answer.")
                else:
                    if question is None or question["id"] != question_id or value not in {
                        option["value"] for option in question["options"]
                    }:
                        raise QuestionConflict("Submit an option from the current question.")
                    answers[question_id] = value
                    connection.execute(
                        "UPDATE question_sessions SET answers = ? WHERE student_id = ?",
                        (json.dumps(answers), student_id),
                    )
                    question = self.next_question(tree, answers)
            if question is None and enrollment["stage"] != "onboarded":
                connection.execute(
                    "UPDATE enrollments SET stage = 'onboarded' WHERE student_id = ?", (student_id,)
                )
            public_question = None if question is None else {
                key: question[key] for key in ("id", "prompt", "options")
            }
            return {"completed": question is None, "question": public_question}
