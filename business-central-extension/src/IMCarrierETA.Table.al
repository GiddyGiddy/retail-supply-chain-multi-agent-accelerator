table 50006 "IM Carrier ETA"
{
    Caption = 'IM Carrier ETA';
    DataClassification = CustomerContent;

    // What tracking says about a purchase order line. Nothing here changes the order by itself.
    fields
    {
        field(1; "Document No."; Code[20])
        {
            Caption = 'Document No.';
            NotBlank = true;
        }
        field(2; "Line No."; Integer)
        {
            Caption = 'Line No.';
        }
        field(3; "Carrier ETA"; Date)
        {
            Caption = 'Carrier ETA';
        }
        field(4; "Proposed Receipt Date"; Date)
        {
            Caption = 'Proposed Receipt Date';
        }
        field(5; Provider; Text[20])
        {
            Caption = 'Provider';
        }
        field(6; "Shipment Reference"; Text[100])
        {
            Caption = 'Shipment Reference';
        }
        field(7; "Expires At"; DateTime)
        {
            Caption = 'Expires At';
        }
    }

    keys
    {
        key(PK; "Document No.", "Line No.")
        {
            Clustered = true;
        }
    }
}
