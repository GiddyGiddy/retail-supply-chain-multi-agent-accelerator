page 50007 "IM Carrier ETA API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'logistics';
    APIVersion = 'v1.0';
    EntityCaption = 'Carrier ETA';
    EntitySetCaption = 'Carrier ETAs';
    EntityName = 'carrierEta';
    EntitySetName = 'carrierEtas';
    ODataKeyFields = SystemId;
    SourceTable = "IM Carrier ETA";
    DelayedInsert = true;
    Extensible = false;

    layout
    {
        area(Content)
        {
            repeater(Group)
            {
                field(id; Rec.SystemId)
                {
                    Caption = 'Id';
                    Editable = false;
                }
                field(documentNumber; Rec."Document No.")
                {
                    Caption = 'Document Number';
                }
                field(lineNumber; Rec."Line No.")
                {
                    Caption = 'Line Number';
                }
                field(carrierEta; Rec."Carrier ETA")
                {
                    Caption = 'Carrier ETA';
                }
                field(proposedReceiptDate; Rec."Proposed Receipt Date")
                {
                    Caption = 'Proposed Receipt Date';
                }
                field(provider; Rec.Provider)
                {
                    Caption = 'Provider';
                }
                field(shipmentReference; Rec."Shipment Reference")
                {
                    Caption = 'Shipment Reference';
                }
                field(expiresAt; Rec."Expires At")
                {
                    Caption = 'Expires At';
                }
            }
        }
    }
}
