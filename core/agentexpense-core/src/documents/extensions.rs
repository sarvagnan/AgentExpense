use indexmap::{IndexMap, IndexSet};
use serde::Serialize;
use serde_json::Value;

use super::{Day, Kebab, Line, Number, Whole};
use crate::decoding::{Unique, choice, closed, object, record, require};
use crate::{Decode, Definitions, FieldError};

choice!(PlainType { Decimal => "decimal", Text => "text", WholeNumber => "whole-number", Date => "date", YesNo => "yes-no" });
choice!(Filler { Agent => "agent", Person => "person" });
choice!(ChoiceType { Choice => "choice" });

record!(PlainField {
    kind: PlainType => "type",
    filled_by: Filler => "filled-by",
    description: Line => "description",
    journal_tag: Kebab => "journal-tag",
});

record!(ChoiceField {
    kind: ChoiceType => "type",
    filled_by: Filler => "filled-by",
    description: Line => "description",
    journal_tag: Kebab => "journal-tag",
    values: Unique<Line> => "values",
} check |field: &ChoiceField| require(!field.values.0.is_empty(), "List should have at least 1 item").map_err(|e| e.at("values")));

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub enum ExtensionField {
    Choice(ChoiceField),
    Plain(PlainField),
}

impl Decode for ExtensionField {
    fn decode_with(value: Value, _: &Definitions) -> Result<Self, FieldError> {
        match ChoiceField::decode(value.clone()) {
            Ok(choice) => Ok(Self::Choice(choice)),
            Err(first) => PlainField::decode(value)
                .map(Self::Plain)
                .map_err(|_| first.at("ChoiceField")),
        }
    }
}

impl ExtensionField {
    pub fn tag(&self) -> &str {
        match self {
            Self::Choice(field) => &field.journal_tag,
            Self::Plain(field) => &field.journal_tag,
        }
    }

    fn decode_value(&self, value: Value) -> Result<ExtensionValue, FieldError> {
        match self {
            Self::Choice(field) => {
                let text = String::decode(value)?;
                if !field.values.0.iter().any(|allowed| **allowed == text) {
                    let values = field
                        .values
                        .0
                        .iter()
                        .map(|s| &**s)
                        .collect::<Vec<_>>()
                        .join(", ");
                    return Err(FieldError::new(format!("must be one of: {values}")));
                }
                Ok(ExtensionValue::Choice(text))
            }
            Self::Plain(field) => match field.kind {
                PlainType::Decimal => Number::decode(value).map(ExtensionValue::Decimal),
                PlainType::Text => Line::decode(value).map(ExtensionValue::Text),
                PlainType::WholeNumber => Whole::decode(value).map(ExtensionValue::Whole),
                PlainType::Date => Day::decode(value).map(ExtensionValue::Date),
                PlainType::YesNo => bool::decode(value).map(ExtensionValue::Boolean),
            },
        }
    }
}

record!(ExtensionDefinition {
    name: Kebab => "name",
    description: Line => "description",
    fields: IndexMap<Kebab, ExtensionField> => "fields",
} check ExtensionDefinition::check);

impl ExtensionDefinition {
    fn check(&self) -> Result<(), FieldError> {
        require(
            !self.fields.is_empty(),
            "Dictionary should have at least 1 item",
        )
        .map_err(|e| e.at("fields"))?;
        let tags: IndexSet<_> = self.fields.values().map(ExtensionField::tag).collect();
        require(tags.len() == self.fields.len(), "journal tags must differ")?;
        let mut clash: Vec<_> = tags
            .into_iter()
            .filter(|tag| {
                matches!(
                    *tag,
                    "id" | "item"
                        | "source"
                        | "serial-number"
                        | "source-row"
                        | "source-page"
                        | "statement-page"
                        | "statement-end"
                        | "reference"
                        | "order-id"
                        | "classification"
                        | "amount"
                        | "reimbursement-group"
                        | "reimbursement-label"
                        | "variable-estimate"
                )
            })
            .collect();
        clash.sort_unstable();
        require(
            clash.is_empty(),
            format!("journal tags clash with core labels: {}", clash.join(", ")),
        )
    }
}

#[derive(Debug, Serialize)]
#[serde(untagged)]
enum ExtensionValue {
    Decimal(Number),
    Text(Line),
    Whole(Whole),
    Date(Day),
    Boolean(bool),
    Choice(String),
}

type ExtensionGroup = IndexMap<String, Option<ExtensionValue>>;

#[derive(Debug, Serialize)]
#[serde(transparent)]
pub struct ExtensionGroups(IndexMap<String, Option<ExtensionGroup>>);

impl Decode for ExtensionGroups {
    fn decode_with(value: Value, definitions: &Definitions) -> Result<Self, FieldError> {
        let mut fields = object(value)?;
        let mut groups = IndexMap::new();
        for (name, definition) in definitions {
            let value = fields
                .shift_remove(name)
                .ok_or_else(|| FieldError::new("Field required").at(name))?;
            let group = if value.is_null() {
                None
            } else {
                Some(decode_group(value, definition).map_err(|e| e.at(name))?)
            };
            groups.insert(name.clone(), group);
        }
        closed(&fields)?;
        Ok(Self(groups))
    }
}

fn decode_group(
    value: Value,
    definition: &ExtensionDefinition,
) -> Result<ExtensionGroup, FieldError> {
    let mut fields = object(value)?;
    let mut group = IndexMap::new();
    for (key, field) in &definition.fields {
        let value = fields
            .shift_remove(&**key)
            .ok_or_else(|| FieldError::new("Field required").at(key))?;
        let value = if value.is_null() {
            None
        } else {
            Some(field.decode_value(value).map_err(|e| e.at(key))?)
        };
        group.insert(key.to_string(), value);
    }
    closed(&fields)?;
    require(
        group.values().any(Option::is_some),
        "a group with no values must be null",
    )?;
    Ok(group)
}
